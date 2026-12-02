// Offline self-test for the component-pool reader.
//
// The reader walks the live game's EntityWorld, which a test process cannot
// attach to.  So this builds the same structure in our own address space --
// component table at +0x90, count at +0x9c, 0xe0-byte entries, a pool whose
// component array sits at +0x10 (size at +0x1c), components carrying their type
// id at +0x10 and a FixedString GUID at +0x28 -- and checks what the reader
// makes of it.  No game code is called and the shipped library is not involved.
//
// Build (from native-bridge-research/, after the library build):
//   xcrun clang++ -std=c++17 -O2 -Wall -Wextra -arch x86_64 \
//     live/character_pool_smoke.mm bin/live-query.o -framework Foundation \
//     -framework CoreFoundation -pthread -o bin/character_pool_smoke
//   env -u DOS2_LIVE_LOG -u DOS2_LIVE_SOCKET bin/character_pool_smoke

#include "live_api.h"

#include <cstdint>
#include <cstdio>
#include <ctime>
#include <cstring>
#include <vector>

namespace {

int g_failures = 0;

void check(bool condition, const char* what)
{
    std::printf("%s %s\n", condition ? "ok" : "FAIL", what);
    if (!condition) ++g_failures;
}

// Interpreted as game memory; every field is written through an offset so the
// layout under test stays visible.
struct Block {
    std::vector<std::uint8_t> bytes;
    explicit Block(std::size_t size) : bytes(size, 0) {}
    std::uintptr_t base() { return reinterpret_cast<std::uintptr_t>(bytes.data()); }
    void* at(std::size_t offset) { return bytes.data() + offset; }
    template <typename T> void put(std::size_t offset, T value)
    {
        std::memcpy(bytes.data() + offset, &value, sizeof(value));
    }
};

// FixedString: the characters are pointed at, and the length sits eight bytes
// before the first character.  One buffer keeps the two contiguous, which is how
// the engine lays it out.
struct GuidText {
    Block storage{288};
    std::uintptr_t pointer() const
    {
        return reinterpret_cast<std::uintptr_t>(storage.bytes.data()) + 16;
    }
    void write(const char* guid)
    {
        const std::size_t length = std::strlen(guid);
        const std::uint16_t stored = static_cast<std::uint16_t>(length);
        std::memcpy(storage.bytes.data() + 8, &stored, sizeof(stored));
        std::memcpy(storage.bytes.data() + 16, guid, length);
    }
};

constexpr std::size_t kWorldEntriesOffset = 0x90;
constexpr std::size_t kWorldCountOffset = 0x9c;
constexpr std::size_t kEntryStride = 0xe0;
constexpr std::size_t kEntryPoolOffset = 0x0;
constexpr std::size_t kEntryTypeIdOffset = 0x8;
constexpr std::size_t kComponentObjectOffset = 8;    // BaseComponent* -> object
constexpr std::size_t kComponentTypeOffset = 0x10;
constexpr std::size_t kObjectGuidOffset = 0x28;
constexpr std::size_t kComponentBlobSize = 0x80;

const char* const kHost = "ac2a5d43-d2f4-4a51-a910-6aab7bbf4a1d";
const char* const kCompanion = "11111111-2222-3333-4444-555555555555";

struct World {
    Block world{0xa0};
    Block entries{0};
    std::vector<Block> pools;
    std::vector<Block> arrays;
    std::vector<Block> objects;
    std::vector<GuidText> texts;

    // One pool per component type; `types[i]` lists the type id of every slot in
    // pool i, so a pool filled with someone else's id fails the self-check.
    void build(const std::vector<std::vector<std::uint64_t>>& types,
        std::size_t data_offset, std::size_t size_offset)
    {
        const std::uint32_t capacity = static_cast<std::uint32_t>(types.size());
        entries = Block(static_cast<std::size_t>(capacity) * kEntryStride);
        world.put<std::uintptr_t>(kWorldEntriesOffset, entries.base());
        world.put<std::uint32_t>(kWorldCountOffset, capacity);
        pools.assign(capacity, Block(0x40));
        arrays.assign(capacity, Block(0));
        for (std::uint32_t index = 0; index < capacity; ++index) {
            const auto& ids = types[index];
            arrays[index] = Block(ids.size() * sizeof(std::uintptr_t));
            pools[index] = Block(0x40);
            pools[index].put<std::uintptr_t>(data_offset, arrays[index].base());
            pools[index].put<std::uint32_t>(size_offset,
                static_cast<std::uint32_t>(ids.size()));
            const std::size_t entry = static_cast<std::size_t>(index) * kEntryStride;
            const std::uintptr_t pool_pointer = pools[index].base();
            std::memcpy(entries.at(entry + kEntryPoolOffset), &pool_pointer,
                sizeof(pool_pointer));
            const std::uint64_t type_id = index;
            std::memcpy(entries.at(entry + kEntryTypeIdOffset), &type_id, sizeof(type_id));
        }
    }

    // Put a component into slot `slot` of pool `index`, with a GUID at object+0x28.
    void place(std::uint32_t index, std::size_t slot, const char* guid,
        std::size_t data_offset, std::int64_t type_override = -1)
    {
        objects.emplace_back(Block(kComponentBlobSize));
        Block& object = objects.back();
        texts.emplace_back();
        GuidText& text = texts.back();
        text.write(guid);
        const std::uintptr_t text_pointer = text.pointer();
        std::memcpy(object.at(kObjectGuidOffset), &text_pointer, sizeof(text_pointer));
        // The reader treats the pooled pointer as the component subobject: the
        // object starts eight bytes earlier, its type id sits at +0x18 and the
        // GUID at +0x28.
        const std::uint64_t type_id = type_override >= 0
            ? static_cast<std::uint64_t>(type_override) : index;
        std::memcpy(object.at(kComponentObjectOffset + kComponentTypeOffset), &type_id,
            sizeof(type_id));
        const std::uintptr_t component = object.base() + kComponentObjectOffset;
        std::memcpy(arrays[index].at(slot * sizeof(std::uintptr_t)), &component,
            sizeof(component));
        (void)data_offset;
    }
};

std::vector<std::vector<std::uint64_t>> empty_types(std::uint32_t capacity)
{
    return std::vector<std::vector<std::uint64_t>>(capacity);
}

bool has_guid(dos2live::CharacterPoolResult& result, const char* wanted)
{
    for (std::uint32_t index = 0; index < result.guid_count; ++index) {
        if (std::strcmp(result.guids[index], wanted) == 0) return true;
    }
    return false;
}

// Happy path: Character at the server index 14, layout {0x10, 0x1c}.
void test_finds_character_pool()
{
    World world;
    auto types = empty_types(33);
    types[14] = {14, 14, 14};
    world.build(types, 0x10, 0x1c);
    world.place(14, 0, "99999999-8888-7777-6666-555555555555", 0x10);
    world.place(14, 1, kHost, 0x10);
    world.place(14, 2, kCompanion, 0x10);
    dos2live::CharacterPoolResult result;
    dos2live::read_character_pool_at(world.world.base(), kHost, result);
    check(result.status == dos2live::CharacterPoolStatus::Ok, "character pool found");
    check(result.pool_index == 14, "pool index is the one holding the host");
    check(result.pool_components == 3, "all three components counted");
    check(result.guid_count == 3, "three GUIDs decoded");
    check(has_guid(result, kHost) && has_guid(result, kCompanion), "host and companion present");
    check(result.stable_passes == 2, "two passes agreed");
    check(result.component_capacity == 33, "component capacity reported");
}

// The client enumeration puts Character at 24; the host GUID must decide, not
// the index.
void test_client_index()
{
    World world;
    auto types = empty_types(38);
    types[24] = {24, 24};
    world.build(types, 0x10, 0x1c);
    world.place(24, 0, kHost, 0x10);
    world.place(24, 1, kCompanion, 0x10);
    dos2live::CharacterPoolResult result;
    dos2live::read_character_pool_at(world.world.base(), kHost, result);
    check(result.status == dos2live::CharacterPoolStatus::Ok, "client index pool found");
    check(result.pool_index == 24, "pool index 24 reported");
    check(result.guid_count == 2, "both client-pool GUIDs decoded");
}

// A pool whose components carry the wrong type id is rejected, so a pool that
// merely looks array-shaped is never believed.
void test_rejects_wrong_type_ids()
{
    World world;
    auto types = empty_types(33);
    types[14] = {15, 15, 15};
    world.build(types, 0x10, 0x1c);
    world.place(14, 0, kHost, 0x10, 15);
    dos2live::CharacterPoolResult result;
    dos2live::read_character_pool_at(world.world.base(), kHost, result);
    check(result.status == dos2live::CharacterPoolStatus::HostNotFound,
        "mismatched type ids rejected");
    check(result.guid_count == 0, "no GUIDs from a rejected pool");
    check(result.pools_valid == 0, "no pool passed the self-check");
}

// An alternative array layout (data at +0x10, size at +0x18) must also work.
void test_alternate_layout()
{
    World world;
    auto types = empty_types(33);
    types[14] = {14, 14};
    world.build(types, 0x10, 0x18);
    world.place(14, 0, kHost, 0x10);
    world.place(14, 1, kCompanion, 0x10);
    dos2live::CharacterPoolResult result;
    dos2live::read_character_pool_at(world.world.base(), kHost, result);
    check(result.status == dos2live::CharacterPoolStatus::Ok, "alternate layout accepted");
    check(result.guid_count == 2, "alternate layout GUIDs decoded");
}

// Host missing from every pool must be reported, not guessed at.
void test_host_missing()
{
    World world;
    auto types = empty_types(33);
    types[14] = {14};
    world.build(types, 0x10, 0x1c);
    world.place(14, 0, "99999999-8888-7777-6666-555555555555", 0x10);
    dos2live::CharacterPoolResult result;
    dos2live::read_character_pool_at(world.world.base(), kHost, result);
    check(result.status == dos2live::CharacterPoolStatus::HostNotFound, "missing host reported");
    check(result.pools_valid >= 1, "the character-shaped pool was still counted");
}

// A zero component capacity is a failed read, not an empty world.
void test_zero_capacity()
{
    World world;
    world.world.put<std::uintptr_t>(kWorldEntriesOffset, world.entries.base() + 0x10);
    world.world.put<std::uint32_t>(kWorldCountOffset, 0);
    dos2live::CharacterPoolResult result;
    dos2live::read_character_pool_at(world.world.base(), kHost, result);
    check(result.status == dos2live::CharacterPoolStatus::PoolUnreadable,
        "zero capacity refused");
}

// An unreadable world pointer must not be followed.
void test_null_world()
{
    dos2live::CharacterPoolResult result;
    dos2live::read_character_pool_at(0, kHost, result);
    check(result.status == dos2live::CharacterPoolStatus::WorldUnavailable,
        "null world refused");
    check(std::strcmp(dos2live::character_pool_status_name(result.status),
        "WorldUnavailable") == 0, "status name is stable text");
}

// Cost of one read with a few hundred characters, which is the size the game
// reports.  Reported, not asserted: the number that matters is on real hardware
// against the real pools, and this only bounds the parsing itself.
void test_timing_with_hundreds()
{
    World world;
    const std::size_t count = 300;
    auto types = empty_types(33);
    types[14].assign(count, 14);
    world.build(types, 0x10, 0x1c);
    char text[64];
    for (std::size_t slot = 0; slot < count; ++slot) {
        if (slot == 0) {
            world.place(14, slot, kHost, 0x10);
            continue;
        }
        std::snprintf(text, sizeof(text), "00000000-0000-4000-8000-%012zu", slot);
        world.place(14, slot, text, 0x10);
    }
    dos2live::CharacterPoolResult* result = new dos2live::CharacterPoolResult();
    const int rounds = 50;
    double total = 0.0;
    double worst = 0.0;
    std::uint32_t decoded = 0;
    for (int round = 0; round < rounds; ++round) {
        struct timespec start {};
        struct timespec end {};
        clock_gettime(CLOCK_MONOTONIC, &start);
        dos2live::read_character_pool_at(world.world.base(), kHost, *result);
        clock_gettime(CLOCK_MONOTONIC, &end);
        const double ms = (double)(end.tv_sec - start.tv_sec) * 1000.0 +
            (double)(end.tv_nsec - start.tv_nsec) / 1e6;
        total += ms;
        if (ms > worst) worst = ms;
        decoded = result->guid_count;
    }
    std::printf("timing components=%zu guids=%u rounds=%d mean_ms=%.3f worst_ms=%.3f\n",
        count, decoded, rounds, total / rounds, worst);
    delete result;
}

}  // namespace

int main()
{
    test_finds_character_pool();
    test_client_index();
    test_rejects_wrong_type_ids();
    test_alternate_layout();
    test_host_missing();
    test_zero_capacity();
    test_null_world();
    test_timing_with_hundreds();
    std::printf(g_failures == 0 ? "all checks passed\n" : "%d checks failed\n", g_failures);
    return g_failures == 0 ? 0 : 1;
}
