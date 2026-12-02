#pragma once

#include <cstdint>

namespace dos2live {

enum class SumStatus : std::uint32_t {
    NotRun,
    Ok,
    InvalidOperands,
    MissingSymbols,
    OsirisUnavailable,
    StoryNotLoaded,
    MappingUnavailable,
    IntegerSumMissing,
    IntegerSumAmbiguous,
    QueryUnavailable,
    QueryFailed,
    UnexpectedOutputType,
    WrongSum,
    NativeException,
    LifecycleChanged,
};

struct SumResult {
    SumStatus status{SumStatus::NotRun};
    std::uint32_t mapping_count{0};
    std::uint32_t function_id{0};
    std::int32_t output{0};
    std::uint8_t output_type{0};
    bool query_called{false};
    bool query_handled{false};
};

// The caller establishes and checks the observed event thread and epoch.
// This routine may run only after the original outermost Event call returns.
void execute_integer_sum(std::int32_t a, std::int32_t b, SumResult& result) noexcept;
const char* sum_status_name(SumStatus status) noexcept;

enum class PlayerStatus : std::uint32_t {
    NotRead,
    Ok,
    MissingSymbols,
    OsirisUnavailable,
    StoryNotLoaded,
    MappingUnavailable,
    AmbiguousMapping,
    HostUnavailable,
    UnexpectedGuidType,
    InvalidGuid,
    QueryUnavailable,
    QueryFailed,
    UnexpectedOutputType,
    InvalidValue,
    NativeException,
    LifecycleChanged,
};

constexpr std::uint32_t kPlayerGuidCapacity = 512;

struct PercentValue {
    float value{0};
    std::uint8_t output_type{0};
    bool query_handled{false};
    bool valid{false};
};

struct PlayerStateResult {
    PlayerStatus status{PlayerStatus::NotRead};
    char guid[kPlayerGuidCapacity]{};
    std::uint16_t guid_length{0};
    std::uint8_t guid_output_type{0};
    bool host_query_handled{false};
    std::uint32_t mapping_count{0};
    std::uint32_t function_ids[4]{}; // host, vitality %, armor %, magic armor %
    std::uint32_t queries_called{0};
    PercentValue vitality;
    PercentValue armor;
    PercentValue magic_armor;
};

// Called under the observer's native admission lock on the approved event TID.
// The result contains owned copies, never retained engine string pointers.
void read_host_player_state(std::uint64_t epoch, PlayerStateResult& result) noexcept;
const char* player_status_name(PlayerStatus status) noexcept;
// Drops the cached name-to-function-id mapping so the next read resolves it
// again for the current story. Called under the observer's admission lock.
void invalidate_player_mappings() noexcept;
constexpr std::uint32_t kReadMaxInputs = 4;
constexpr std::uint32_t kReadTextCapacity = 256;
constexpr std::uint32_t kReadMaxBatch = 64;

struct ReadQuerySpec {
    const char* name{nullptr};
    std::uint32_t index{0};
    std::uint8_t input_count{0};
    std::uint8_t input_types[kReadMaxInputs]{};
    std::uint8_t output_type{0};
};

struct ReadInput {
    char text[kReadTextCapacity]{};
    std::int32_t integer{0};
    float real{0};
};

struct ReadRequest {
    std::uint32_t query_index{0};
    ReadInput inputs[kReadMaxInputs]{};
};

enum class ReadStatus : std::uint32_t {
    NotRead,
    Ok,
    InvalidRequest,
    MissingSymbols,
    OsirisUnavailable,
    StoryNotLoaded,
    MappingUnavailable,
    QueryMissing,
    AmbiguousMapping,
    QueryUnavailable,
    QueryFailed,
    UnexpectedOutputType,
    InvalidValue,
    OutputTooLong,
    NativeException,
    LifecycleChanged,
};

struct ReadResult {
    ReadStatus status{ReadStatus::NotRead};
    std::uint32_t query_index{0};
    std::uint32_t mapping_count{0};
    std::uint32_t function_id{0};
    std::uint8_t output_type{0};
    bool query_called{false};
    bool query_handled{false};
    bool valid{false};
    std::int32_t integer{0};
    float real{0};
    char text[kReadTextCapacity]{};
};

const ReadQuerySpec* find_read_query(const char* name) noexcept;
const ReadQuerySpec* read_query_spec(std::uint32_t index) noexcept;
std::uint32_t read_query_count() noexcept;
// Called under the observer's admission lock on the approved event TID, after
// the original outermost Event returns. The caller checks the epoch again after
// this call; returned text is copied and never retains engine-owned pointers.
void execute_read_batch(std::uint64_t epoch, const ReadRequest* requests,
    std::uint32_t count, ReadResult* results) noexcept;
const char* read_status_name(ReadStatus status) noexcept;

constexpr std::uint32_t kCharacterSkillLimit = 128;
constexpr std::uint32_t kCharacterStatusLimit = 128;

// The byte fields and status flags are raw native state, not castability claims.
struct CharacterSkillSnapshotEntry {
    char id[kReadTextCapacity]{};
    float active_cooldown{0};
    std::uint8_t activation_state{0};
    std::uint8_t learned_state{0};
    std::uint8_t zero_memory_state{0};
    bool skill_object_present{false}; // Other skill details are unavailable when false.
};

struct CharacterStatusSnapshotEntry {
    char id[kReadTextCapacity]{};
    std::uint8_t flags_88{0}; // Raw byte; HasActiveStatus applies further rules.
};

enum class CharacterNativeSnapshotStatus : std::uint32_t {
    NotRead,
    Ok,
    InvalidRequest,
    MissingSymbols,
    UnsupportedImage,
    OsirisUnavailable,
    StoryNotLoaded,
    CharacterUnavailable,
    StatsUnavailable,
    SkillManagerUnavailable,
    InvalidValue,
    OutputTooLong,
    CapacityExceeded,
    NativeException,
    LifecycleChanged,
};

struct CharacterNativeSnapshotResult {
    CharacterNativeSnapshotStatus status{CharacterNativeSnapshotStatus::NotRead};
    std::uint32_t skill_count{0};
    std::uint32_t status_count{0};
    bool skill_manager_present{false};
    bool status_manager_present{false};
    std::int32_t vitality_current{0};
    std::int32_t vitality_max{0};
    std::int32_t physical_armor_current{0};
    std::int32_t physical_armor_max{0};
    std::int32_t magic_armor_current{0};
    std::int32_t magic_armor_max{0};
    CharacterSkillSnapshotEntry skills[kCharacterSkillLimit]{};
    CharacterStatusSnapshotEntry statuses[kCharacterStatusLimit]{};
};
// Only rows below skill_count/status_count are written; unused rows are untouched.

// Called under the observer admission lock on the approved event TID, after
// the outermost Event returns. All strings and rows are owned copies; status Ok
// means both lists and all absolute stat fields were read completely.
// The observer rechecks epoch after return and reports LifecycleChanged when needed.
void read_character_skills(std::uint64_t epoch, const char* guid,
    CharacterNativeSnapshotResult& result) noexcept;
const char* character_native_snapshot_status_name(
    CharacterNativeSnapshotStatus status) noexcept;

constexpr std::uint32_t kNativeInventoryItemLimit = 256;

struct NativeInventoryItemSnapshot {
    char id[kReadTextCapacity]{};
};

enum class NativeInventorySnapshotStatus : std::uint32_t {
    NotRead,
    Ok,
    InvalidRequest,
    MissingSymbols,
    UnsupportedImage,
    OsirisUnavailable,
    StoryNotLoaded,
    HolderUnavailable,
    InventoryUnavailable,
    InvalidValue,
    OutputTooLong,
    CapacityExceeded,
    NativeException,
    LifecycleChanged,
};

struct CharacterInventorySnapshotResult {
    NativeInventorySnapshotStatus status{NativeInventorySnapshotStatus::NotRead};
    std::uint32_t item_count{0};
    bool inventory_present{false};
    bool complete{false};
    NativeInventoryItemSnapshot items[kNativeInventoryItemLimit]{};
};

// Reads direct ItemsBySlot rows without dispatching StoryEvent or inventory calls.
// Only rows below item_count are written; the observer checks epoch after return.
void read_inventory_contents(std::uint64_t epoch, const char* holder_guid,
    CharacterInventorySnapshotResult& result) noexcept;
const char* native_inventory_snapshot_status_name(
    NativeInventorySnapshotStatus status) noexcept;

// Reads only the already-cached mapping for this epoch; no native calls.
bool is_priority_player_event(std::uint64_t epoch, std::uint32_t event_id) noexcept;

// ---------------------------------------------------------------------------
// Component-pool enumeration (read-only).
//
// A save only holds the characters it knew about; an enemy spawned for an
// encounter, or a body killed after the last save, exists only as engine
// components.  The world keeps one pool per component type, reached from
// EntityWorld + 0x90 (entries 0xe0 apart, count at +0x9c); each entry holds the
// pool pointer at +0x0 and its type id at +0x8.  Walking a pool gives every live
// component, which is what the save cannot tell us.
//
// The pool's own array layout is not documented for this build, so the reader
// tries the plausible (data, size) pairs and only accepts a pool whose sampled
// components all carry the type id of the pool they came from.  The character
// pool is then identified by finding the host GUID inside it -- not by trusting
// a type id, which differs between the server and client enumerations.
//
// Nothing here writes memory or calls game code; every read goes through
// mach_vm_read_overwrite and a bad pointer is reported, not fatal.
// ---------------------------------------------------------------------------
enum class CharacterPoolStatus {
    NotRead,
    Ok,
    UnsupportedImage,
    WorldUnavailable,
    PoolUnreadable,
    HostNotFound,
    Unstable,
    CapacityExceeded,
};

constexpr std::uint32_t kCharacterPoolLimit = 2048;
constexpr std::uint32_t kCharacterPoolPoolsLimit = 32;

struct CharacterPoolResult {
    CharacterPoolStatus status{CharacterPoolStatus::NotRead};
    std::uint32_t component_capacity{0};   // EntityWorld component slots
    std::uint32_t pool_index{0};           // component type index of the character pool
    std::uint32_t pools_valid{0};          // pools that passed the layout self-check
    std::uint32_t pool_components{0};      // live components in the character pool
    std::uint32_t guid_count{0};
    std::uint32_t stable_passes{0};        // 2 when two reads agreed
    bool host_found{false};
    double duration_ms{0.0};
    char guids[kCharacterPoolLimit][kReadTextCapacity]{};
};

// Reads the world twice; returns Ok only when both passes agree on the pool and
// the component count.  `host_guid` is the player's GUID, used to pick the
// character pool without trusting a type index.
void read_character_pool(const char* host_guid, CharacterPoolResult& result) noexcept;

// Same two-pass walk starting from an EntityWorld address the caller already
// has.  The smoke test feeds it a synthetic world in our own process, which is
// the only way to exercise the parsing without the game running.
void read_character_pool_at(std::uintptr_t entity_world, const char* host_guid,
    CharacterPoolResult& result) noexcept;
const char* character_pool_status_name(CharacterPoolStatus status) noexcept;

constexpr std::uint32_t kPartyFrameLimit = 16;
constexpr std::uint32_t kFrameStatusLimit = 16;

// Absolute vitality and armor for one character, read through the same native
// resolver and stat offsets as read_character_skills (which supplies the host).
struct CharacterVitals {
    bool valid{false};
    std::int32_t vitality_current{0};
    std::int32_t vitality_max{0};
    std::int32_t physical_armor_current{0};
    std::int32_t physical_armor_max{0};
    std::int32_t magic_armor_current{0};
    std::int32_t magic_armor_max{0};
};

// Called under the observer admission lock on the approved event TID. Never
// reads skills or statuses, so one call costs a resolve plus a few fields.
CharacterNativeSnapshotStatus read_character_vitals(const char* guid,
    CharacterVitals& result) noexcept;

// Read-only status list for one character: resolves the character object and
// walks only its status manager. Skills and the max-vitality getter are not
// touched. At most kFrameStatusLimit ids are returned; longer lists truncate.
struct CharacterStatusList {
    CharacterNativeSnapshotStatus status{CharacterNativeSnapshotStatus::NotRead};
    std::uint32_t count{0};
    bool manager_present{false};
    char ids[kFrameStatusLimit][kReadTextCapacity]{};
};

// Called under the observer admission lock on the approved event TID. The
// observer rechecks the epoch after return; ids are owned copies.
void read_character_statuses(std::uint64_t epoch, const char* guid,
    CharacterStatusList& result) noexcept;

struct PartyCharacterSample {
    char guid[kReadTextCapacity]{};
    char name[kReadTextCapacity]{};   // GetStatString fallback; callers may map GUIDs to names
    bool party_member{false};
    bool player{false};
    bool enemy{false};
    bool dead{false};
    bool vitality_valid{false};
    bool armor_valid{false};
    bool magic_armor_valid{false};
    bool distance_valid{false};
    float vitality_pct{0};
    float armor_pct{0};
    float magic_armor_pct{0};
    float distance{0};
    CharacterVitals vitals{};
    // Filled only for the nearest non-party characters by read_party_frame,
    // refreshed at most once every five seconds per GUID and epoch. A failed
    // refresh leaves statuses_read false and does not change any other field.
    bool statuses_read{false};
    std::uint32_t status_count{0};
    char statuses[kFrameStatusLimit][kReadTextCapacity]{};
};

struct PartyFrameResult {
    std::uint32_t count{0};
    PartyCharacterSample characters[kPartyFrameLimit]{};
};

// Reads one frame for the host plus the given candidate GUIDs (party members and
// recently seen characters). Called under the observer's admission lock on the
// approved event TID after the outer Event returns. The first candidate is used
// as the reference for enemy checks and distances; pass the host first.
void read_party_frame(std::uint64_t epoch, const char* const* candidates,
    std::uint32_t count, PartyFrameResult& result) noexcept;

} // namespace dos2live
