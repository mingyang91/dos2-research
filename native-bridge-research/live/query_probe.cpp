#include "live_api.h"

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <dlfcn.h>
#include <cmath>
#include <limits>
#include <memory>
#include <mach/mach.h>
#include <mach/mach_vm.h>
#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#include <mach/machine.h>
#include <time.h>
#include <unistd.h>

namespace dos2live {
namespace {

// This probe is tied to the installed x86_64 macOS libOsirisDLL. RTLD_NOLOAD
// keeps resolution from loading a second engine image or running its initializers.

constexpr char kGetOsirisObjectSymbol[] = "_ZN7COsiris15GetOsirisObjectEv";
constexpr char kNoStoryLoadedSymbol[] = "_ZNK7COsiris13NoStoryLoadedEv";
constexpr char kGetFunctionMappingsSymbol[] =
    "_ZN7COsiris19GetFunctionMappingsEPP11MappingInfoPj";
constexpr char kFreeFunctionMappingsSymbol[] =
    "_ZN7COsiris20FreeFunctionMappingsEP11MappingInfoj";
constexpr char kDivQuerySymbol[] = "_ZNK4CDIV5queryEjP16COsiArgumentDesc";
constexpr char kDivGlobalSymbol[] = "DIV";

constexpr std::uint8_t kIntegerType = 1;
constexpr std::uint32_t kIntegerSumArity = 3;
constexpr std::uint8_t kRealType = 3;
// story_header.div registers GUIDSTRING as 5 and CHARACTERGUID as its alias 6.
constexpr std::uint8_t kGuidStringType = 5;
constexpr std::uint8_t kCharacterGuidType = 6;
constexpr std::uint32_t kHostCharacterArity = 1;
constexpr std::uint32_t kPercentQueryArity = 2;
constexpr std::uint8_t kStringType = 4;
constexpr std::uint8_t kItemGuidType = 7;
constexpr std::uint8_t kLevelTemplateGuidType = 10;

// Every entry below is declared as a query in the installed resources/story_header.div.
// Mapping arity is the number of inputs plus the single output. Resource tuples
// are binding metadata, not runtime IDs; live IDs come from GetFunctionMappings.
constexpr ReadQuerySpec kReadQueries[] = {
    {"CharacterGetHostCharacter", 0, 0, {}, kCharacterGuidType},
    {"CharacterGetLevel", 1, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterIsDead", 2, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterIsDeadOrFeign", 3, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterIsIncapacitated", 4, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterCanFight", 5, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterGetBaseAttribute", 6, 2, {kCharacterGuidType, kStringType}, kIntegerType},
    {"CharacterGetAttribute", 7, 2, {kCharacterGuidType, kStringType}, kIntegerType},
    {"CharacterGetBaseAbility", 8, 2, {kCharacterGuidType, kStringType}, kIntegerType},
    {"CharacterGetAbility", 9, 2, {kCharacterGuidType, kStringType}, kIntegerType},
    {"CharacterHasTalent", 10, 2, {kCharacterGuidType, kStringType}, kIntegerType},
    {"CharacterHasSkill", 11, 2, {kCharacterGuidType, kStringType}, kIntegerType},
    {"CharacterGetAttributePoints", 12, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterGetAbilityPoints", 13, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterGetCivilAbilityPoints", 14, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterGetTalentPoints", 15, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterGetBaseSourcePoints", 16, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterGetSourcePoints", 17, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterGetMaxSourcePoints", 18, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterGetHitpointsPercentage", 19, 1, {kCharacterGuidType}, kRealType},
    {"CharacterGetArmorPercentage", 20, 1, {kCharacterGuidType}, kRealType},
    {"CharacterGetMagicArmorPercentage", 21, 1, {kCharacterGuidType}, kRealType},
    {"HasActiveStatus", 22, 2, {kGuidStringType, kStringType}, kIntegerType},
    {"HasAppliedStatus", 23, 2, {kGuidStringType, kStringType}, kIntegerType},
    {"GetStatusType", 24, 1, {kStringType}, kStringType},
    {"GetStatusTurns", 25, 2, {kGuidStringType, kStringType}, kIntegerType},
    {"IsSkillActive", 26, 2, {kGuidStringType, kStringType}, kIntegerType},
    {"IsSourceSkill", 27, 1, {kStringType}, kIntegerType},
    {"ItemGetAmount", 28, 1, {kItemGuidType}, kIntegerType},
    {"ItemIsInCharacterInventory", 29, 2, {kItemGuidType, kCharacterGuidType}, kIntegerType},
    {"ItemIsInInventory", 30, 1, {kItemGuidType}, kIntegerType},
    {"ItemIsContainer", 31, 1, {kItemGuidType}, kIntegerType},
    {"ItemHasOnUse", 32, 2, {kItemGuidType, kStringType}, kIntegerType},
    {"ItemGetDurability", 33, 1, {kItemGuidType}, kIntegerType},
    {"ItemGetHealthPoints", 34, 1, {kItemGuidType}, kIntegerType},
    {"ItemGetEquipmentSlot", 35, 1, {kItemGuidType}, kStringType},
    {"ItemGetUseRemotely", 36, 1, {kItemGuidType}, kIntegerType},
    {"ItemIsEquipable", 37, 1, {kItemGuidType}, kIntegerType},
    {"GetStatString", 38, 1, {kGuidStringType}, kStringType},
    {"ObjectExists", 39, 1, {kGuidStringType}, kIntegerType},
    {"ObjectIsCharacter", 40, 1, {kGuidStringType}, kIntegerType},
    {"ObjectIsItem", 41, 1, {kGuidStringType}, kIntegerType},
    {"GetUUID", 42, 1, {kGuidStringType}, kStringType},
    {"QuestAccepted", 43, 2, {kCharacterGuidType, kStringType}, kIntegerType},
    {"QuestIsClosed", 44, 2, {kCharacterGuidType, kStringType}, kIntegerType},
    {"QuestHasUpdate", 45, 3, {kCharacterGuidType, kStringType, kStringType}, kIntegerType},
    {"QuestUpdateExists", 46, 2, {kStringType, kStringType}, kIntegerType},
    {"QuestIsShared", 47, 2, {kCharacterGuidType, kStringType}, kIntegerType},
    {"CanUserRest", 48, 4, {kCharacterGuidType, kStringType, kRealType, kRealType}, kIntegerType},
    {"CharacterIsPartyMember", 49, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterIsPlayer", 50, 1, {kCharacterGuidType}, kIntegerType},
    {"CharacterIsEnemy", 51, 2, {kCharacterGuidType, kCharacterGuidType}, kIntegerType},
    {"GetDistanceTo", 52, 2, {kGuidStringType, kGuidStringType}, kRealType},
};
constexpr std::size_t kReadQueryCount = sizeof(kReadQueries) / sizeof(kReadQueries[0]);
constexpr std::size_t kPlayerQueryCount = 4;
constexpr std::size_t kPriorityEventCount = 7;
constexpr std::size_t kDivQueryCallbackOffset = 16;
// Main-image preferred addresses from the hash-locked x86_64 executable.
constexpr std::uintptr_t kMainPreferredImageBase = 0x100000000ull;
constexpr std::uintptr_t kIsSkillActiveCallbackAddress = 0x100743db0ull;
constexpr std::uintptr_t kCharacterResolverAddress = 0x1009bf810ull;
constexpr std::uintptr_t kMaxVitalityAddress = 0x1007b24c0ull;
constexpr std::uintptr_t kHasActiveStatusCallbackAddress = 0x10073cb80ull;
constexpr std::uintptr_t kInventoryLaunchCallbackAddress = 0x1007400a0ull;
constexpr std::uintptr_t kItemResolverAddress = 0x1009bf8b0ull;
constexpr std::uintptr_t kComponentResolverAddress = 0x100115246ull;
constexpr std::uintptr_t kComponentTypeGetterAddress = 0x100116bf8ull;
constexpr std::uintptr_t kInventoryFactorySlot0x1015020c8 = 0x1015020c8ull;
constexpr std::uintptr_t kItemInventorySentinelSlot = 0x10144b1f0ull;
constexpr std::uintptr_t kWorldOwnerSlot0x101502048 = 0x101502048ull;
constexpr std::uintptr_t kItemComponentTypeSlot0x101502380 = 0x101502380ull;

constexpr std::size_t kInventoryHandleOffset = 0x140;
constexpr std::size_t kInventoryFactoryComponentsOffset = 0x10;
constexpr std::size_t kInventoryFactoryCountOffset = 0x1c;
constexpr std::size_t kInventoryFactorySaltsOffset = 0x30;
constexpr std::size_t kInventoryItemsOffset = 0x68;
constexpr std::size_t kInventoryItemCountOffset = 0x74;
constexpr std::size_t kWorldOwnerEntityWorldOffset = 0x140;
// The iterator's EntityWorld component array begins at +0x90; upstream Array
// layout places its size at +0x9c, with native entries spaced 0xe0 bytes apart.
constexpr std::size_t kEntityWorldComponentsOffset = 0x90;
constexpr std::size_t kEntityWorldComponentsCountOffset = 0x9c;
constexpr std::size_t kEntityComponentEntrySize = 0xe0;
constexpr std::size_t kEntityComponentPoolOffset = 0;
constexpr std::size_t kComponentPoolLookupVtableOffset = 0x28;
constexpr std::size_t kInventoryItemBaseAdjustment = 8;
constexpr std::size_t kInventoryGetGuidVtableOffset = 0x38;
constexpr std::uint64_t kInventoryHandleSaltMask = 0x3fffffull;
constexpr std::uint32_t kMaxInventoryArraySlots = 4096;

constexpr std::uint8_t kInventoryLaunchPrologue[] = {
    0x55, 0x48, 0x89, 0xe5, 0x41, 0x57, 0x41, 0x56, 0x41,
    0x55, 0x41, 0x54, 0x53, 0x48, 0x83, 0xec, 0x58,
};
constexpr std::uint8_t kItemResolverPrologue[] = {
    0x55, 0x48, 0x89, 0xe5, 0x53, 0x48, 0x83, 0xec, 0x28,
};
constexpr std::uint8_t kComponentResolverPrologue[] = {
    0x55, 0x48, 0x89, 0xe5, 0x41, 0x56, 0x53, 0x48,
    0x89, 0xf3, 0x49, 0x89, 0xfe, 0x48, 0x89, 0xdf,
};
constexpr std::uint8_t kComponentTypeGetterPrologue[] = {
    0x55, 0x48, 0x89, 0xe5, 0x48, 0x8b, 0x07, 0x5d, 0xc3,
};

constexpr std::size_t kCharacterStatsOffset = 0x138;
constexpr std::size_t kCharacterStatusManagerOffset = 0x1a0;
constexpr std::size_t kCharacterSkillManagerOffset = 0x1a8;
constexpr std::size_t kSkillBucketCountOffset = 0x10;
constexpr std::size_t kSkillBucketsOffset = 0x18;
constexpr std::size_t kSkillNodeKeyOffset = 0x8;
constexpr std::size_t kSkillNodeValueOffset = 0x10;
constexpr std::size_t kSkillCooldownOffset = 0xd0;
constexpr std::size_t kSkillActivationOffset = 0xd4;
constexpr std::size_t kSkillLearnedOffset = 0xd5;
constexpr std::size_t kSkillZeroMemoryOffset = 0xd6;
constexpr std::size_t kStatusArrayOffset = 0x130;
constexpr std::size_t kStatusCountOffset = 0x13c;
constexpr std::size_t kStatusIdOffset = 0x20;
constexpr std::size_t kStatusFlagsOffset = 0x88;
constexpr std::size_t kCurrentVitalityOffset = 0x1b0;
constexpr std::size_t kCurrentPhysicalArmorOffset = 0x1b4;
constexpr std::size_t kCurrentMagicArmorOffset = 0x1b8;
constexpr std::size_t kMaxPhysicalArmorOffset = 0x320;
constexpr std::size_t kMaxMagicArmorOffset = 0x328;
constexpr std::size_t kMaxSkillBuckets = 4096;
constexpr std::uint8_t kIsSkillActivePrologue[] = {
    0x55, 0x48, 0x89, 0xe5, 0x41, 0x57, 0x41, 0x56, 0x53, 0x50,
};
constexpr std::uint8_t kCharacterResolverPrologue[] = {
    0x55, 0x48, 0x89, 0xe5, 0x53, 0x48, 0x83, 0xec, 0x28,
};
constexpr std::uint8_t kMaxVitalityPrologue[] = {
    0x55, 0x48, 0x89, 0xe5, 0x53, 0x50, 0x48, 0x8b, 0x9f, 0x38,
    0x01, 0x00, 0x00, 0x83, 0xbb, 0x1c, 0x03, 0x00, 0x00, 0x00,
};
constexpr std::uint8_t kHasActiveStatusPrologue[] = {
    0x55, 0x48, 0x89, 0xe5, 0x41, 0x57, 0x41, 0x56,
    0x41, 0x55, 0x41, 0x54, 0x53, 0x50,
};

// ABI evidence from the real dylib's x86_64 disassembly:
//   bool COsiris::NoStoryLoaded() const                 (this in rdi, bool in al)
//   void COsiris::GetFunctionMappings(MappingInfo**, u32*)
//                                                      (this/rdi, out/rsi, count/rdx)
//   void COsiris::FreeFunctionMappings(MappingInfo*, u32)
//                                                      (this/rdi, map/rsi, count/edx)
//   bool CDIV::query(u32, COsiArgumentDesc*) const     (this/rdi, id/esi, args/rdx)
// Get/FreeFunctionMappings use the same COsiris instance as this probe's getter.
// The DIV global is a 40-byte table; its query callback is at byte offset 16.
// Resource basis: resources/story_header.div declares
// query IntegerSum([in](INTEGER)_A, [in](INTEGER)_B, [out](INTEGER)_Sum)
// (2,0,0,1), matching the installed Shared/Origins header. That tuple is
// declaration binding metadata, not a runtime function ID; only the unique
// live GetFunctionMappings entry supplies the handle used below.
// The caller must check the observed thread/epoch and call this only after the
// original outermost Event invocation has returned.
struct MappingInfo {
    const char* name;
    std::uint32_t id;
    std::uint32_t num_params;
};
static_assert(sizeof(MappingInfo) == 16);
static_assert(offsetof(MappingInfo, name) == 0);
static_assert(offsetof(MappingInfo, id) == 8);
static_assert(offsetof(MappingInfo, num_params) == 12);

union ArgumentValue {
    std::int32_t integer;
    float real;
    std::uint64_t raw;
};

struct ArgumentDesc {
    std::uint8_t type_id;
    std::uint8_t reserved[7];
    ArgumentValue value;
    ArgumentDesc* next;
};
static_assert(sizeof(ArgumentDesc) == 24);
static_assert(offsetof(ArgumentDesc, type_id) == 0);
static_assert(offsetof(ArgumentDesc, value) == 8);
static_assert(offsetof(ArgumentDesc, next) == 16);
// The reviewed character resolver's argument getter reads only the pointer at
// offset 8. This aligned shell matches that exact dependency, not a C++ vtable.
struct alignas(16) NativeValue {
    std::uint64_t unused{0};
    const char* guid{nullptr};
};
static_assert(sizeof(NativeValue) == 16);
static_assert(alignof(NativeValue) == 16);
static_assert(offsetof(NativeValue, guid) == 8);
struct alignas(16) NativeComponentLookup {
    std::uint64_t component_type{0};
    std::uint64_t handle{0};
};
static_assert(sizeof(NativeComponentLookup) == 16);
static_assert(alignof(NativeComponentLookup) == 16);
static_assert(offsetof(NativeComponentLookup, handle) == 8);

using ResolveItem = void* (*)(const NativeValue*, std::uint32_t);
using ResolveComponentByHandle = void* (*)(const void*, const NativeComponentLookup*);
using GetGuid = const void* (*)(const void*);

using ResolveCharacter = void* (*)(const NativeValue*, std::uint32_t);
using GetMaxVitality = std::int32_t (*)(const void*);

using GetOsirisObject = void* (*)();
using NoStoryLoaded = bool (*)(const void*);
using GetFunctionMappings = void (*)(void*, MappingInfo**, std::uint32_t*);
using FreeFunctionMappings = void (*)(void*, MappingInfo*, std::uint32_t);
using DivQuery = bool (*)(const void*, std::uint32_t, ArgumentDesc*);
using DivQueryCallback = bool (*)(std::uint32_t, ArgumentDesc*);

struct DivLayout {
    std::byte prefix[kDivQueryCallbackOffset];
    DivQueryCallback query_callback;
    std::byte suffix[16];
};
static_assert(sizeof(DivLayout) == 40);
static_assert(offsetof(DivLayout, query_callback) == kDivQueryCallbackOffset);
static_assert(sizeof(DivQueryCallback) == sizeof(void*));

struct NativeApi {
    void* image{};
    GetOsirisObject get_osiris_object{};
    NoStoryLoaded no_story_loaded{};
    GetFunctionMappings get_function_mappings{};
    FreeFunctionMappings free_function_mappings{};
    DivQuery div_query{};
    void* div_global{};
};

void* lookup_symbol(void* image, const char* name) noexcept
{
    (void)dlerror();
    return dlsym(image, name);
}

NativeApi resolve_native_api() noexcept
{
    NativeApi api{};
    const char* library_path = std::getenv("DOS2_LIVE_OSIRIS_LIBRARY");
    if (library_path == nullptr || library_path[0] == '\0') {
        return api;
    }
    api.image = dlopen(library_path, RTLD_NOW | RTLD_LOCAL | RTLD_NOLOAD);
    if (api.image == nullptr) {
        return api;
    }

    api.get_osiris_object = reinterpret_cast<GetOsirisObject>(
        lookup_symbol(api.image, kGetOsirisObjectSymbol));
    api.no_story_loaded = reinterpret_cast<NoStoryLoaded>(
        lookup_symbol(api.image, kNoStoryLoadedSymbol));
    api.get_function_mappings = reinterpret_cast<GetFunctionMappings>(
        lookup_symbol(api.image, kGetFunctionMappingsSymbol));
    api.free_function_mappings = reinterpret_cast<FreeFunctionMappings>(
        lookup_symbol(api.image, kFreeFunctionMappingsSymbol));
    api.div_query = reinterpret_cast<DivQuery>(lookup_symbol(api.image, kDivQuerySymbol));
    api.div_global = lookup_symbol(api.image, kDivGlobalSymbol);
    return api;
}

const NativeApi& native_api() noexcept
{
    // The hook's sole caller runs on the observed event thread. Keep the
    // already-loaded image referenced for the process lifetime after resolving.
    static const NativeApi api = resolve_native_api();
    return api;
}

bool has_common_symbols(const NativeApi& api) noexcept
{
    return api.image != nullptr && api.get_osiris_object != nullptr &&
        api.no_story_loaded != nullptr && api.get_function_mappings != nullptr &&
        api.free_function_mappings != nullptr && api.div_global != nullptr;
}

bool has_character_read_symbols(const NativeApi& api) noexcept
{
    return api.image != nullptr && api.get_osiris_object != nullptr &&
        api.no_story_loaded != nullptr;
}

bool has_required_symbols(const NativeApi& api) noexcept
{
    return has_common_symbols(api) && api.div_query != nullptr;
}

struct MappingOwner {
    const NativeApi& api;
    void* osiris;
    MappingInfo*& mappings;
    std::uint32_t& count;
    SumResult& result;

    void release() noexcept
    {
        if (mappings == nullptr) {
            return;
        }
        MappingInfo* owned = mappings;
        mappings = nullptr;
        try {
            api.free_function_mappings(osiris, owned, count);
        } catch (...) {
            result.status = SumStatus::NativeException;
        }
    }

    ~MappingOwner() noexcept { release(); }
};

struct CachedFunction {
    std::uint32_t id{};
    std::uint8_t matches{};
};

struct PlayerMappingCache {
    bool initialized{};
    std::uint64_t epoch{};
    void* osiris{};
    PlayerStatus mapping_status{PlayerStatus::NotRead};
    std::uint32_t mapping_count{};
    std::uint32_t mapping_attempts{};
    CachedFunction queries[kPlayerQueryCount]{};
    CachedFunction priority_events[kPriorityEventCount]{};
    CachedFunction read_queries[kReadQueryCount]{};
};

// A load can publish its mapping table a little after the epoch advances, so a
// failed enumeration is retried a bounded number of times for that epoch.
constexpr std::uint32_t kMappingRetryLimit = 8;

constexpr const char* kPlayerQueryNames[kPlayerQueryCount] = {
    "CharacterGetHostCharacter",
    "CharacterGetHitpointsPercentage",
    "CharacterGetArmorPercentage",
    "CharacterGetMagicArmorPercentage",
};
constexpr std::uint32_t kPlayerQueryArities[kPlayerQueryCount] = {
    kHostCharacterArity,
    kPercentQueryArity,
    kPercentQueryArity,
    kPercentQueryArity,
};
constexpr const char* kPriorityEventNames[kPriorityEventCount] = {
    "CharacterVitalityChanged",
    "CharacterDied",
    "CharacterResurrected",
    "CharacterStatusApplied",
    "CharacterStatusRemoved",
    "ItemEquipped",
    "ItemUnEquipped",
};
constexpr std::uint32_t kPriorityEventArities[kPriorityEventCount] = {
    2, 1, 1, 3, 3, 2, 2,
};

PlayerMappingCache& player_mapping_cache() noexcept
{
    // Native access and cache mutation are serialized by the observer's
    // recursive admission lock on the approved event thread.
    static PlayerMappingCache cache{};
    return cache;
}

void record_mapping(CachedFunction& cached, const MappingInfo& mapping,
    const char* name, std::uint32_t arity) noexcept
{
    if (mapping.name == nullptr || mapping.num_params != arity ||
        std::strcmp(mapping.name, name) != 0) {
        return;
    }
    if (cached.matches == 0) {
        cached.id = mapping.id;
        cached.matches = 1;
    } else {
        cached.id = 0;
        cached.matches = 2;
    }
}

bool is_unique_mapping(const CachedFunction& mapping) noexcept
{
    return mapping.matches == 1;
}

PlayerMappingCache& resolve_player_mappings(std::uint64_t epoch, void* osiris,
    const NativeApi& api) noexcept
{
    PlayerMappingCache& cache = player_mapping_cache();
    const bool same_story = cache.initialized && cache.epoch == epoch && cache.osiris == osiris;
    if (same_story && (cache.mapping_status == PlayerStatus::Ok ||
                       cache.mapping_attempts >= kMappingRetryLimit)) {
        return cache;
    }

    const std::uint32_t attempts = same_story ? cache.mapping_attempts + 1 : 1;
    cache = PlayerMappingCache{};
    cache.initialized = true;
    cache.epoch = epoch;
    cache.osiris = osiris;
    cache.mapping_attempts = attempts;
    // A successful enumeration is cached for the whole epoch. A failed one is
    // cached only until the retry budget above runs out.
    cache.mapping_status = PlayerStatus::NativeException;

    MappingInfo* mappings = nullptr;
    std::uint32_t mapping_count = 0;
    struct PlayerMappingOwner {
        const NativeApi& api;
        void* osiris;
        MappingInfo*& mappings;
        std::uint32_t& count;
        bool release_failed{};

        void release() noexcept
        {
            if (mappings == nullptr) {
                return;
            }
            MappingInfo* owned = mappings;
            mappings = nullptr;
            try {
                api.free_function_mappings(osiris, owned, count);
            } catch (...) {
                release_failed = true;
            }
        }

        ~PlayerMappingOwner() noexcept { release(); }
    } owner{api, osiris, mappings, mapping_count};

    try {
        api.get_function_mappings(osiris, &mappings, &mapping_count);
    } catch (...) {
        return cache;
    }
    cache.mapping_count = mapping_count;
    if (mappings == nullptr) {
        owner.release();
        cache.mapping_status = owner.release_failed
            ? PlayerStatus::NativeException
            : PlayerStatus::MappingUnavailable;
        return cache;
    }

    for (std::uint32_t i = 0; i < mapping_count; ++i) {
        const MappingInfo& mapping = mappings[i];
        for (std::size_t j = 0; j < kPlayerQueryCount; ++j) {
            record_mapping(cache.queries[j], mapping,
                kPlayerQueryNames[j], kPlayerQueryArities[j]);
        }
        for (std::size_t j = 0; j < kPriorityEventCount; ++j) {
            record_mapping(cache.priority_events[j], mapping,
                kPriorityEventNames[j], kPriorityEventArities[j]);
        }
        for (std::size_t j = 0; j < kReadQueryCount; ++j) {
            record_mapping(cache.read_queries[j], mapping,
                kReadQueries[j].name,
                static_cast<std::uint32_t>(kReadQueries[j].input_count) + 1);
        }
    }

    owner.release();
    cache.mapping_status = owner.release_failed
        ? PlayerStatus::NativeException
        : PlayerStatus::Ok;
    return cache;
}

PlayerStatus query_mapping_status(const CachedFunction& mapping,
    PlayerStatus missing_status) noexcept
{
    if (mapping.matches > 1) {
        return PlayerStatus::AmbiguousMapping;
    }
    return mapping.matches == 0 ? missing_status : PlayerStatus::Ok;
}

bool copy_host_guid(const ArgumentDesc& output, PlayerStateResult& result) noexcept
{
    const std::uint8_t type = output.type_id;
    result.guid_output_type = type;
    if (type != kGuidStringType && type != kCharacterGuidType) {
        result.status = PlayerStatus::UnexpectedGuidType;
        return false;
    }

    const char* source = reinterpret_cast<const char*>(output.value.raw);
    if (source == nullptr) {
        result.status = PlayerStatus::InvalidGuid;
        return false;
    }

    std::size_t length = 0;
    while (length < kPlayerGuidCapacity && source[length] != '\0') {
        ++length;
    }
    if (length == 0 || length == kPlayerGuidCapacity) {
        result.status = PlayerStatus::InvalidGuid;
        return false;
    }

    // OsiToLua pushes these string-like values without freeing the engine's
    // pointer. Copy while the query result is live; never free or retain it.
    std::memcpy(result.guid, source, length + 1);
    result.guid_length = static_cast<std::uint16_t>(length);
    return true;
}

bool set_percent_result(const ArgumentDesc& output, bool handled,
    PercentValue& value) noexcept
{
    value.query_handled = handled;
    value.output_type = output.type_id;
    if (!handled || output.type_id != kRealType || !std::isfinite(output.value.real)) {
        return false;
    }
    value.value = output.value.real;
    value.valid = true;
    return true;
}

bool is_text_type(std::uint8_t type) noexcept
{
    return type == kStringType ||
        (type >= kGuidStringType && type <= kLevelTemplateGuidType);
}

bool has_bounded_terminator(const char* text, std::size_t capacity) noexcept
{
    for (std::size_t i = 0; i < capacity; ++i) {
        if (text[i] == '\0') {
            return true;
        }
    }
    return false;
}

bool valid_read_request(const ReadQuerySpec& spec, const ReadRequest& request) noexcept
{
    if (spec.name == nullptr || spec.input_count > kReadMaxInputs ||
        (spec.output_type != kIntegerType && spec.output_type != kRealType &&
         !is_text_type(spec.output_type))) {
        return false;
    }
    for (std::uint8_t i = 0; i < spec.input_count; ++i) {
        const std::uint8_t type = spec.input_types[i];
        if (type == kIntegerType) {
            continue;
        }
        if (type == kRealType) {
            if (!std::isfinite(request.inputs[i].real)) {
                return false;
            }
            continue;
        }
        if (!is_text_type(type) ||
            !has_bounded_terminator(request.inputs[i].text, kReadTextCapacity)) {
            return false;
        }
    }
    return true;
}

ReadStatus read_mapping_status(PlayerStatus status) noexcept
{
    switch (status) {
    case PlayerStatus::Ok: return ReadStatus::Ok;
    case PlayerStatus::MappingUnavailable: return ReadStatus::MappingUnavailable;
    case PlayerStatus::NativeException: return ReadStatus::NativeException;
    default: return ReadStatus::NativeException;
    }
}

ReadStatus copy_read_text(std::uint64_t raw, char* destination) noexcept
{
    const char* source = reinterpret_cast<const char*>(raw);
    if (source == nullptr) {
        return ReadStatus::InvalidValue;
    }
    std::size_t length = 0;
    while (length < kReadTextCapacity && source[length] != '\0') {
        ++length;
    }
    if (length == kReadTextCapacity) {
        return ReadStatus::OutputTooLong;
    }
    std::memcpy(destination, source, length + 1);
    return ReadStatus::Ok;
}

void execute_read_request(const NativeApi& api, const ReadQuerySpec& spec,
    const ReadRequest& request, ReadResult& result) noexcept
{
    ArgumentDesc arguments[kReadMaxInputs + 1]{};
    for (std::uint8_t i = 0; i < spec.input_count; ++i) {
        ArgumentDesc& argument = arguments[i];
        const std::uint8_t type = spec.input_types[i];
        argument.type_id = type;
        if (type == kIntegerType) {
            argument.value.integer = request.inputs[i].integer;
        } else if (type == kRealType) {
            argument.value.real = request.inputs[i].real;
        } else {
            argument.value.raw = static_cast<std::uint64_t>(
                reinterpret_cast<std::uintptr_t>(request.inputs[i].text));
        }
        argument.next = &arguments[i + 1];
    }

    ArgumentDesc& output = arguments[spec.input_count];
    output.type_id = spec.output_type;
    output.next = nullptr;
    result.query_called = true;
    try {
        result.query_handled = api.div_query(api.div_global,
            result.function_id, arguments);
    } catch (...) {
        result.status = ReadStatus::NativeException;
        return;
    }
    result.output_type = output.type_id;
    if (!result.query_handled) {
        result.status = ReadStatus::QueryFailed;
        return;
    }
    if (output.type_id != spec.output_type) {
        result.status = ReadStatus::UnexpectedOutputType;
        return;
    }

    ReadStatus value_status = ReadStatus::Ok;
    if (output.type_id == kIntegerType) {
        result.integer = output.value.integer;
    } else if (output.type_id == kRealType) {
        if (!std::isfinite(output.value.real)) {
            value_status = ReadStatus::InvalidValue;
        } else {
            result.real = output.value.real;
        }
    } else if (is_text_type(output.type_id)) {
        value_status = copy_read_text(output.value.raw, result.text);
    } else {
        value_status = ReadStatus::InvalidValue;
    }
    result.status = value_status;
    result.valid = value_status == ReadStatus::Ok;
}

void set_pending_read_status(std::uint32_t count, ReadResult* results,
    ReadStatus status) noexcept
{
    for (std::uint32_t i = 0; i < count; ++i) {
        if (results[i].status == ReadStatus::NotRead) {
            results[i].status = status;
        }
    }
}
bool read_native_memory(std::uintptr_t address, void* destination,
    std::size_t size) noexcept
{
    if (address == 0 || destination == nullptr || size == 0) {
        return false;
    }
    mach_vm_size_t copied = 0;
    const kern_return_t result = mach_vm_read_overwrite(mach_task_self(),
        static_cast<mach_vm_address_t>(address),
        static_cast<mach_vm_size_t>(size),
        static_cast<mach_vm_address_t>(reinterpret_cast<std::uintptr_t>(destination)),
        &copied);
    return result == KERN_SUCCESS && copied == size;
}

template <typename T>
bool read_native_value(std::uintptr_t address, T& value) noexcept
{
    return read_native_memory(address, &value, sizeof(value));
}

bool add_native_offset(std::uintptr_t base, std::size_t offset,
    std::uintptr_t& address) noexcept
{
    if (base == 0 || offset > std::numeric_limits<std::uintptr_t>::max() - base) {
        return false;
    }
    address = base + offset;
    return true;
}

template <std::size_t Size>
bool matches_native_prologue(std::uintptr_t address,
    const std::uint8_t (&expected)[Size]) noexcept
{
    std::uint8_t actual[Size]{};
    return read_native_memory(address, actual, Size) &&
        std::memcmp(actual, expected, Size) == 0;
}

bool relocate_main_address(std::uintptr_t preferred, std::intptr_t slide,
    std::uintptr_t& runtime) noexcept
{
    if (preferred < kMainPreferredImageBase ||
        preferred > static_cast<std::uintptr_t>(
            std::numeric_limits<std::intptr_t>::max())) {
        return false;
    }
    const std::intptr_t signed_preferred = static_cast<std::intptr_t>(preferred);
    if ((slide > 0 && signed_preferred >
            std::numeric_limits<std::intptr_t>::max() - slide) ||
        (slide < 0 && signed_preferred <
            std::numeric_limits<std::intptr_t>::min() - slide)) {
        return false;
    }
    const std::intptr_t relocated = signed_preferred + slide;
    if (relocated <= 0) {
        return false;
    }
    runtime = static_cast<std::uintptr_t>(relocated);
    return true;
}

struct CharacterNativeFunctions {
    ResolveCharacter resolve_character{};
    GetMaxVitality get_max_vitality{};
};

bool resolve_character_native_functions(CharacterNativeFunctions& functions) noexcept
{
#if defined(__x86_64__)
    const mach_header* header = _dyld_get_image_header(0);
    if (header == nullptr || header->magic != MH_MAGIC_64 ||
        header->cputype != CPU_TYPE_X86_64 || header->filetype != MH_EXECUTE) {
        return false;
    }
    const std::intptr_t slide = _dyld_get_image_vmaddr_slide(0);
    std::uintptr_t is_skill_active = 0;
    std::uintptr_t resolver = 0;
    std::uintptr_t max_vitality = 0;
    std::uintptr_t has_active_status = 0;
    if (!relocate_main_address(kIsSkillActiveCallbackAddress, slide,
            is_skill_active) ||
        !relocate_main_address(kCharacterResolverAddress, slide, resolver) ||
        !relocate_main_address(kMaxVitalityAddress, slide, max_vitality) ||
        !relocate_main_address(kHasActiveStatusCallbackAddress, slide,
            has_active_status) ||
        !matches_native_prologue(is_skill_active, kIsSkillActivePrologue) ||
        !matches_native_prologue(resolver, kCharacterResolverPrologue) ||
        !matches_native_prologue(max_vitality, kMaxVitalityPrologue) ||
        !matches_native_prologue(has_active_status, kHasActiveStatusPrologue)) {
        return false;
    }
    functions.resolve_character = reinterpret_cast<ResolveCharacter>(resolver);
    functions.get_max_vitality = reinterpret_cast<GetMaxVitality>(max_vitality);
    return true;
#else
    (void)functions;
    return false;
#endif
}
struct NativeInventoryFunctions {
    ResolveCharacter resolve_character{};
    ResolveItem resolve_item{};
    ResolveComponentByHandle resolve_component_by_handle{};
    std::uintptr_t inventory_factory_pointer_slot{};
    std::uintptr_t item_inventory_sentinel_slot{};
    std::uintptr_t world_owner_pointer_slot{};
    std::uintptr_t item_component_type_slot{};
};

bool resolve_native_inventory_functions(NativeInventoryFunctions& functions) noexcept
{
#if defined(__x86_64__)
    CharacterNativeFunctions character_functions{};
    if (!resolve_character_native_functions(character_functions)) {
        return false;
    }
    const std::intptr_t slide = _dyld_get_image_vmaddr_slide(0);
    std::uintptr_t inventory_launch = 0;
    std::uintptr_t item_resolver = 0;
    std::uintptr_t component_resolver = 0;
    std::uintptr_t component_type_getter = 0;
    if (!relocate_main_address(kInventoryLaunchCallbackAddress, slide,
            inventory_launch) ||
        !relocate_main_address(kItemResolverAddress, slide,
            item_resolver) ||
        !relocate_main_address(kComponentResolverAddress, slide,
            component_resolver) ||
        !relocate_main_address(kComponentTypeGetterAddress, slide,
            component_type_getter) ||
        !relocate_main_address(kInventoryFactorySlot0x1015020c8, slide,
            functions.inventory_factory_pointer_slot) ||
        !relocate_main_address(kItemInventorySentinelSlot, slide,
            functions.item_inventory_sentinel_slot) ||
        !relocate_main_address(kWorldOwnerSlot0x101502048, slide,
            functions.world_owner_pointer_slot) ||
        !relocate_main_address(kItemComponentTypeSlot0x101502380, slide,
            functions.item_component_type_slot) ||
        !matches_native_prologue(inventory_launch, kInventoryLaunchPrologue) ||
        !matches_native_prologue(item_resolver,
            kItemResolverPrologue) ||
        !matches_native_prologue(component_resolver,
            kComponentResolverPrologue) ||
        !matches_native_prologue(component_type_getter,
            kComponentTypeGetterPrologue)) {
        return false;
    }
    functions.resolve_character = character_functions.resolve_character;
    functions.resolve_item = reinterpret_cast<ResolveItem>(item_resolver);
    functions.resolve_component_by_handle =
        reinterpret_cast<ResolveComponentByHandle>(component_resolver);
    return true;
#else
    (void)functions;
    return false;
#endif
}

template <typename T>
bool read_native_field(std::uintptr_t base, std::size_t offset,
    T& value) noexcept
{
    std::uintptr_t address = 0;
    return add_native_offset(base, offset, address) &&
        read_native_value(address, value);
}

CharacterNativeSnapshotStatus copy_native_cstring(std::uintptr_t source,
    char* destination, std::size_t capacity, std::size_t page_size) noexcept
{
    if (source == 0 || destination == nullptr || capacity == 0 || page_size == 0) {
        return CharacterNativeSnapshotStatus::InvalidValue;
    }
    destination[0] = '\0';
    std::uint8_t chunk_bytes[32]{};
    std::size_t length = 0;
    while (length < capacity) {
        std::uintptr_t address = 0;
        if (!add_native_offset(source, length, address)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }
        std::size_t chunk_size = capacity - length;
        if (chunk_size > sizeof(chunk_bytes)) {
            chunk_size = sizeof(chunk_bytes);
        }
        const std::size_t page_remaining = page_size - address % page_size;
        if (chunk_size > page_remaining) {
            chunk_size = page_remaining;
        }
        if (chunk_size == 0 ||
            !read_native_memory(address, chunk_bytes, chunk_size)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }
        for (std::size_t i = 0; i < chunk_size; ++i) {
            const char value = static_cast<char>(chunk_bytes[i]);
            destination[length + i] = value;
            if (value == '\0') {
                return CharacterNativeSnapshotStatus::Ok;
            }
        }
        length += chunk_size;
    }
    return CharacterNativeSnapshotStatus::OutputTooLong;
}

// Pinned upstream BaseString.h stores FixedString::Str as char const* and hashes
// that pointer. The map key and status ID pointers below are bounded-copied only.
struct NativeSkillMapNode {
    std::uintptr_t next;
    std::uintptr_t key;
    std::uintptr_t skill;
};
static_assert(sizeof(NativeSkillMapNode) == 3 * sizeof(std::uintptr_t));
static_assert(offsetof(NativeSkillMapNode, next) == 0);
static_assert(offsetof(NativeSkillMapNode, key) == kSkillNodeKeyOffset);
static_assert(offsetof(NativeSkillMapNode, skill) == kSkillNodeValueOffset);

// Skill field globals identify ActiveCooldown at d0 and IsActivated/IsLearned/
// ZeroMemory at d4/d5/d6; preserve the three byte states without castability claims.
struct NativeSkillFields {
    float active_cooldown;
    std::uint8_t activation_state;
    std::uint8_t learned_state;
    std::uint8_t zero_memory_state;
    std::uint8_t reserved;
};
static_assert(sizeof(NativeSkillFields) == 8);
static_assert(offsetof(NativeSkillFields, active_cooldown) == 0);
static_assert(offsetof(NativeSkillFields, activation_state) ==
    kSkillActivationOffset - kSkillCooldownOffset);
static_assert(offsetof(NativeSkillFields, learned_state) ==
    kSkillLearnedOffset - kSkillCooldownOffset);
static_assert(offsetof(NativeSkillFields, zero_memory_state) ==
    kSkillZeroMemoryOffset - kSkillCooldownOffset);

bool is_native_pointer_aligned(std::uintptr_t pointer) noexcept
{
    return pointer != 0 && (pointer % alignof(void*)) == 0;
}

CharacterNativeSnapshotStatus read_native_skills(std::uintptr_t character,
    std::size_t page_size, CharacterNativeSnapshotResult& result) noexcept
{
    std::uintptr_t manager = 0;
    if (!read_native_field(character, kCharacterSkillManagerOffset, manager)) {
        return CharacterNativeSnapshotStatus::InvalidValue;
    }
    if (manager == 0) {
        result.skill_manager_present = false;
        return CharacterNativeSnapshotStatus::SkillManagerUnavailable;
    }
    result.skill_manager_present = true;
    if (!is_native_pointer_aligned(manager)) {
        return CharacterNativeSnapshotStatus::InvalidValue;
    }

    std::uint32_t bucket_count = 0;
    std::uintptr_t buckets = 0;
    if (!read_native_field(manager, kSkillBucketCountOffset, bucket_count) ||
        !read_native_field(manager, kSkillBucketsOffset, buckets)) {
        return CharacterNativeSnapshotStatus::InvalidValue;
    }
    if (bucket_count > kMaxSkillBuckets) {
        return CharacterNativeSnapshotStatus::CapacityExceeded;
    }
    if (bucket_count == 0) {
        return CharacterNativeSnapshotStatus::InvalidValue;
    }
    if (!is_native_pointer_aligned(buckets)) {
        return CharacterNativeSnapshotStatus::InvalidValue;
    }

    std::uintptr_t visited[kCharacterSkillLimit];
    std::size_t visited_count = 0;
    for (std::uint32_t bucket_index = 0; bucket_index < bucket_count; ++bucket_index) {
        const std::size_t bucket_offset =
            static_cast<std::size_t>(bucket_index) * sizeof(std::uintptr_t);
        std::uintptr_t bucket_address = 0;
        if (!add_native_offset(buckets, bucket_offset, bucket_address)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }
        std::uintptr_t node_address = 0;
        if (!read_native_value(bucket_address, node_address)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }
        while (node_address != 0) {
            if (!is_native_pointer_aligned(node_address)) {
                return CharacterNativeSnapshotStatus::InvalidValue;
            }
            for (std::size_t i = 0; i < visited_count; ++i) {
                if (visited[i] == node_address) {
                    return CharacterNativeSnapshotStatus::InvalidValue;
                }
            }
            if (visited_count == kCharacterSkillLimit) {
                return CharacterNativeSnapshotStatus::CapacityExceeded;
            }
            visited[visited_count++] = node_address;

            NativeSkillMapNode node{};
            if (!read_native_value(node_address, node) || node.key == 0) {
                return CharacterNativeSnapshotStatus::InvalidValue;
            }
            if (result.skill_count == kCharacterSkillLimit) {
                return CharacterNativeSnapshotStatus::CapacityExceeded;
            }

            CharacterSkillSnapshotEntry& entry = result.skills[result.skill_count];
            entry.id[0] = '\0';
            entry.active_cooldown = 0;
            entry.activation_state = 0;
            entry.learned_state = 0;
            entry.zero_memory_state = 0;
            entry.skill_object_present = false;
            const CharacterNativeSnapshotStatus string_status = copy_native_cstring(
                node.key, entry.id, kReadTextCapacity, page_size);
            if (string_status != CharacterNativeSnapshotStatus::Ok) {
                return string_status;
            }

            if (node.skill != 0) {
                if (!is_native_pointer_aligned(node.skill)) {
                    return CharacterNativeSnapshotStatus::InvalidValue;
                }
                NativeSkillFields fields{};
                if (!read_native_field(node.skill, kSkillCooldownOffset, fields) ||
                    !std::isfinite(fields.active_cooldown)) {
                    return CharacterNativeSnapshotStatus::InvalidValue;
                }
                entry.active_cooldown = fields.active_cooldown;
                entry.activation_state = fields.activation_state;
                entry.learned_state = fields.learned_state;
                entry.zero_memory_state = fields.zero_memory_state;
                entry.skill_object_present = true;
            }
            ++result.skill_count;
            node_address = node.next;
        }
    }
    return CharacterNativeSnapshotStatus::Ok;
}

CharacterNativeSnapshotStatus read_native_statuses(std::uintptr_t character,
    std::size_t page_size, CharacterNativeSnapshotResult& result) noexcept
{
    std::uintptr_t manager = 0;
    if (!read_native_field(character, kCharacterStatusManagerOffset, manager)) {
        return CharacterNativeSnapshotStatus::InvalidValue;
    }
    if (manager == 0) {
        result.status_manager_present = false;
        return CharacterNativeSnapshotStatus::Ok;
    }
    result.status_manager_present = true;
    if (!is_native_pointer_aligned(manager)) {
        return CharacterNativeSnapshotStatus::InvalidValue;
    }

    std::uint32_t count = 0;
    std::uintptr_t statuses = 0;
    if (!read_native_field(manager, kStatusArrayOffset, statuses) ||
        !read_native_field(manager, kStatusCountOffset, count)) {
        return CharacterNativeSnapshotStatus::InvalidValue;
    }
    if (count > kCharacterStatusLimit) {
        return CharacterNativeSnapshotStatus::CapacityExceeded;
    }
    if (count == 0) {
        return CharacterNativeSnapshotStatus::Ok;
    }
    if (!is_native_pointer_aligned(statuses)) {
        return CharacterNativeSnapshotStatus::InvalidValue;
    }

    for (std::uint32_t i = 0; i < count; ++i) {
        const std::size_t item_offset = static_cast<std::size_t>(i) *
            sizeof(std::uintptr_t);
        std::uintptr_t item_address = 0;
        if (!add_native_offset(statuses, item_offset, item_address)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }
        std::uintptr_t status = 0;
        if (!read_native_value(item_address, status) ||
            !is_native_pointer_aligned(status)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }

        std::uintptr_t id = 0;
        std::uint8_t flags = 0;
        if (!read_native_field(status, kStatusIdOffset, id) || id == 0 ||
            !read_native_field(status, kStatusFlagsOffset, flags)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }
        CharacterStatusSnapshotEntry& entry = result.statuses[result.status_count];
        entry.id[0] = '\0';
        entry.flags_88 = flags;
        const CharacterNativeSnapshotStatus string_status = copy_native_cstring(
            id, entry.id, kReadTextCapacity, page_size);
        if (string_status != CharacterNativeSnapshotStatus::Ok) {
            return string_status;
        }
        ++result.status_count;
    }
    return CharacterNativeSnapshotStatus::Ok;
}
NativeInventorySnapshotStatus resolve_inventory_handle(std::uintptr_t holder,
    std::uintptr_t factory_pointer_slot, std::uintptr_t sentinel_pointer_slot,
    std::uintptr_t& inventory) noexcept
{
    inventory = 0;
    std::uint64_t handle = 0;
    if (!read_native_field(holder, kInventoryHandleOffset, handle)) {
        return NativeInventorySnapshotStatus::InvalidValue;
    }
    if (sentinel_pointer_slot != 0) {
        std::uintptr_t sentinel_address = 0;
        std::uint64_t excluded_handle = 0;
        if (!read_native_value(sentinel_pointer_slot, sentinel_address) ||
            !is_native_pointer_aligned(sentinel_address) ||
            !read_native_value(sentinel_address, excluded_handle)) {
            return NativeInventorySnapshotStatus::InvalidValue;
        }
        if (handle == excluded_handle) {
            return NativeInventorySnapshotStatus::InventoryUnavailable;
        }
    }
    const std::uint32_t index = static_cast<std::uint32_t>(handle);
    const std::uint32_t salt = static_cast<std::uint32_t>(
        (handle >> 32) & kInventoryHandleSaltMask);
    if (handle == 0 || salt == 0) {
        return NativeInventorySnapshotStatus::InventoryUnavailable;
    }

    std::uintptr_t factory = 0;
    if (!read_native_value(factory_pointer_slot, factory)) {
        return NativeInventorySnapshotStatus::InvalidValue;
    }
    if (!is_native_pointer_aligned(factory)) {
        return NativeInventorySnapshotStatus::InventoryUnavailable;
    }
    std::uint32_t factory_count = 0;
    std::uintptr_t components = 0;
    std::uintptr_t salts = 0;
    if (!read_native_field(factory, kInventoryFactoryCountOffset, factory_count) ||
        !read_native_field(factory, kInventoryFactoryComponentsOffset, components) ||
        !read_native_field(factory, kInventoryFactorySaltsOffset, salts)) {
        return NativeInventorySnapshotStatus::InvalidValue;
    }
    if (index >= factory_count) {
        return NativeInventorySnapshotStatus::InventoryUnavailable;
    }
    if (!is_native_pointer_aligned(components) ||
        !is_native_pointer_aligned(salts)) {
        return NativeInventorySnapshotStatus::InvalidValue;
    }

    std::uintptr_t salt_address = 0;
    std::uintptr_t component_address = 0;
    if (!add_native_offset(salts,
            static_cast<std::size_t>(index) * sizeof(std::uint32_t), salt_address) ||
        !add_native_offset(components,
            static_cast<std::size_t>(index) * sizeof(std::uintptr_t),
            component_address)) {
        return NativeInventorySnapshotStatus::InvalidValue;
    }
    std::uint32_t stored_salt = 0;
    if (!read_native_value(salt_address, stored_salt)) {
        return NativeInventorySnapshotStatus::InvalidValue;
    }
    if (stored_salt != salt) {
        return NativeInventorySnapshotStatus::InventoryUnavailable;
    }
    if (!read_native_value(component_address, inventory) ||
        !is_native_pointer_aligned(inventory)) {
        inventory = 0;
        return NativeInventorySnapshotStatus::InventoryUnavailable;
    }
    return NativeInventorySnapshotStatus::Ok;
}

NativeInventorySnapshotStatus copy_inventory_item_guid(std::uintptr_t item,
    char* destination, std::size_t page_size)
{
    if (!is_native_pointer_aligned(item)) {
        return NativeInventorySnapshotStatus::InvalidValue;
    }
    std::uintptr_t vtable = 0;
    if (!read_native_value(item, vtable) || !is_native_pointer_aligned(vtable)) {
        return NativeInventorySnapshotStatus::InvalidValue;
    }
    std::uintptr_t get_guid_address = 0;
    if (!read_native_field(vtable, kInventoryGetGuidVtableOffset,
            get_guid_address) || get_guid_address == 0) {
        return NativeInventorySnapshotStatus::InvalidValue;
    }

    const auto get_guid = reinterpret_cast<GetGuid>(get_guid_address);
    const void* fixed_string = get_guid(reinterpret_cast<const void*>(item));
    if (fixed_string == nullptr) {
        return NativeInventorySnapshotStatus::InvalidValue;
    }
    std::uintptr_t string_address = 0;
    if (!read_native_value(reinterpret_cast<std::uintptr_t>(fixed_string),
            string_address)) {
        return NativeInventorySnapshotStatus::InvalidValue;
    }
    const CharacterNativeSnapshotStatus copy_status = copy_native_cstring(
        string_address, destination, kReadTextCapacity, page_size);
    if (copy_status == CharacterNativeSnapshotStatus::OutputTooLong) {
        return NativeInventorySnapshotStatus::OutputTooLong;
    }
    return copy_status == CharacterNativeSnapshotStatus::Ok
        ? NativeInventorySnapshotStatus::Ok
        : NativeInventorySnapshotStatus::InvalidValue;
}

} // namespace

void invalidate_player_mappings() noexcept
{
    // Only the observer's admission lock serializes cache access, so the caller
    // must hold it; no sample can then observe a partially cleared cache.
    player_mapping_cache() = PlayerMappingCache{};
}

const ReadQuerySpec* find_read_query(const char* name) noexcept
{
    if (name == nullptr) {
        return nullptr;
    }
    for (const ReadQuerySpec& spec : kReadQueries) {
        if (std::strcmp(spec.name, name) == 0) {
            return &spec;
        }
    }
    return nullptr;
}

const ReadQuerySpec* read_query_spec(std::uint32_t index) noexcept
{
    if (index >= kReadQueryCount || kReadQueries[index].index != index) {
        return nullptr;
    }
    return &kReadQueries[index];
}

std::uint32_t read_query_count() noexcept
{
    return static_cast<std::uint32_t>(kReadQueryCount);
}

void execute_read_batch(std::uint64_t epoch, const ReadRequest* requests,
    std::uint32_t count, ReadResult* results) noexcept
{
    if (results == nullptr) {
        return;
    }
    const std::uint32_t bounded_count = count > kReadMaxBatch
        ? kReadMaxBatch : count;
    for (std::uint32_t i = 0; i < bounded_count; ++i) {
        results[i] = ReadResult{};
        if (requests != nullptr) {
            results[i].query_index = requests[i].query_index;
        }
        if (count > kReadMaxBatch || requests == nullptr) {
            results[i].status = ReadStatus::InvalidRequest;
            continue;
        }
        const ReadQuerySpec* spec = read_query_spec(requests[i].query_index);
        if (spec == nullptr || !valid_read_request(*spec, requests[i])) {
            results[i].status = ReadStatus::InvalidRequest;
        }
    }
    if (count > kReadMaxBatch || requests == nullptr || bounded_count == 0) {
        return;
    }

    bool has_valid_request = false;
    for (std::uint32_t i = 0; i < bounded_count; ++i) {
        if (results[i].status == ReadStatus::NotRead) {
            has_valid_request = true;
            break;
        }
    }
    if (!has_valid_request) {
        return;
    }

    try {
        const NativeApi& api = native_api();
        if (!has_required_symbols(api)) {
            set_pending_read_status(bounded_count, results, ReadStatus::MissingSymbols);
            return;
        }
        void* osiris = api.get_osiris_object();
        if (osiris == nullptr) {
            set_pending_read_status(bounded_count, results, ReadStatus::OsirisUnavailable);
            return;
        }
        if (api.no_story_loaded(osiris)) {
            set_pending_read_status(bounded_count, results, ReadStatus::StoryNotLoaded);
            return;
        }

        PlayerMappingCache& mappings = resolve_player_mappings(epoch, osiris, api);
        for (std::uint32_t i = 0; i < bounded_count; ++i) {
            if (results[i].status == ReadStatus::NotRead) {
                results[i].mapping_count = mappings.mapping_count;
            }
        }
        if (mappings.mapping_status != PlayerStatus::Ok) {
            set_pending_read_status(bounded_count, results,
                read_mapping_status(mappings.mapping_status));
            return;
        }

        for (std::uint32_t i = 0; i < bounded_count; ++i) {
            ReadResult& result = results[i];
            if (result.status != ReadStatus::NotRead) {
                continue;
            }
            const ReadQuerySpec& spec = *read_query_spec(requests[i].query_index);
            const CachedFunction& mapping = mappings.read_queries[spec.index];
            if (mapping.matches > 1) {
                result.status = ReadStatus::AmbiguousMapping;
            } else if (mapping.matches == 0) {
                result.status = ReadStatus::QueryMissing;
            } else {
                result.function_id = mapping.id;
            }
        }

        DivQueryCallback query_callback = nullptr;
        const auto* div_bytes = static_cast<const std::byte*>(api.div_global);
        std::memcpy(&query_callback, div_bytes + kDivQueryCallbackOffset,
            sizeof(query_callback));
        if (query_callback == nullptr) {
            set_pending_read_status(bounded_count, results, ReadStatus::QueryUnavailable);
            return;
        }

        for (std::uint32_t i = 0; i < bounded_count; ++i) {
            ReadResult& result = results[i];
            if (result.status != ReadStatus::NotRead) {
                continue;
            }
            const ReadQuerySpec& spec = *read_query_spec(requests[i].query_index);
            execute_read_request(api, spec, requests[i], result);
        }
    } catch (...) {
        set_pending_read_status(bounded_count, results, ReadStatus::NativeException);
    }
}


namespace {

constexpr std::uint32_t kPartyFrameQueryCount = 9;

void copy_frame_text(char* destination, std::size_t capacity, const char* source) noexcept
{
    std::size_t length = 0;
    if (source != nullptr) {
        while (length + 1 < capacity && source[length] != '\0') {
            ++length;
        }
        std::memcpy(destination, source, length);
    }
    destination[length] = '\0';
}

void set_frame_input(ReadInput& input, const char* text) noexcept
{
    std::size_t length = 0;
    if (text != nullptr) {
        while (length + 1 < kReadTextCapacity && text[length] != '\0') {
            ++length;
        }
        std::memcpy(input.text, text, length);
    }
    input.text[length] = '\0';
}

bool valid_frame_guid(const char* text) noexcept
{
    if (text == nullptr) {
        return false;
    }
    std::size_t length = 0;
    while (length < kReadTextCapacity && text[length] != '\0') {
        const char c = text[length];
        const bool allowed = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') ||
            (c >= 'A' && c <= 'F') || c == '-';
        if (!allowed) {
            return false;
        }
        ++length;
    }
    return length >= 8 && length < kReadTextCapacity;
}

int frame_group(const PartyCharacterSample& entry) noexcept
{
    if (entry.party_member || entry.player) {
        return 0;
    }
    return entry.enemy ? 1 : 2;
}

bool frame_before(const PartyCharacterSample& first,
    const PartyCharacterSample& second) noexcept
{
    const int group_first = frame_group(first);
    const int group_second = frame_group(second);
    if (group_first != group_second) {
        return group_first < group_second;
    }
    if (first.distance_valid != second.distance_valid) {
        return first.distance_valid;
    }
    if (first.distance_valid && second.distance_valid && first.distance != second.distance) {
        return first.distance < second.distance;
    }
    return std::strcmp(first.guid, second.guid) < 0;
}

// Status refreshes are throttled per GUID: one frame costs at most eight native
// status walks and a given GUID at most one every five seconds. The table is
// touched only from read_party_frame, which the observer calls under its
// admission lock. Entries are keyed by GUID and epoch so a reload never reuses
// strings read from a previous story.
constexpr std::uint32_t kFrameStatusRefreshLimit = 8;
constexpr std::uint32_t kFrameStatusCacheCapacity = 32;
constexpr std::uint64_t kFrameStatusRefreshNs = 5000000000ull;

struct FrameStatusCacheEntry {
    char guid[kReadTextCapacity]{};
    std::uint64_t epoch{0};
    std::uint64_t refreshed_ns{0};
    std::uint32_t count{0};
    bool read_ok{false};
    char ids[kFrameStatusLimit][kReadTextCapacity]{};
};

FrameStatusCacheEntry g_frame_status_cache[kFrameStatusCacheCapacity];
std::uint32_t g_frame_status_cache_count = 0;

void copy_cached_frame_statuses(const FrameStatusCacheEntry& cached,
    PartyCharacterSample& entry) noexcept
{
    if (!cached.read_ok) {
        return;
    }
    entry.statuses_read = true;
    entry.status_count = cached.count;
    for (std::uint32_t i = 0; i < cached.count; ++i) {
        copy_frame_text(entry.statuses[i], kReadTextCapacity, cached.ids[i]);
    }
}

bool frame_status_clock(std::uint64_t& now) noexcept
{
    timespec value{};
    if (::clock_gettime(CLOCK_MONOTONIC, &value) != 0 || value.tv_sec < 0) {
        return false;
    }
    now = static_cast<std::uint64_t>(value.tv_sec) * 1000000000ull +
        static_cast<std::uint64_t>(value.tv_nsec);
    return true;
}

void attach_nearby_statuses(std::uint64_t epoch, PartyFrameResult& result) noexcept
{
    if (result.count == 0) {
        return;
    }
    std::uint64_t now = 0;
    if (!frame_status_clock(now)) {
        return;
    }
    std::uint32_t considered = 0;
    for (std::uint32_t index = 0;
         index < result.count && considered < kFrameStatusRefreshLimit; ++index) {
        PartyCharacterSample& entry = result.characters[index];
        if (entry.party_member || entry.player) {
            continue;
        }
        ++considered;

        FrameStatusCacheEntry* slot = nullptr;
        for (std::uint32_t i = 0; i < g_frame_status_cache_count; ++i) {
            if (std::strcmp(g_frame_status_cache[i].guid, entry.guid) == 0) {
                slot = &g_frame_status_cache[i];
                break;
            }
        }
        if (slot == nullptr) {
            if (g_frame_status_cache_count < kFrameStatusCacheCapacity) {
                slot = &g_frame_status_cache[g_frame_status_cache_count++];
            } else {
                slot = &g_frame_status_cache[0];
                for (std::uint32_t i = 1; i < kFrameStatusCacheCapacity; ++i) {
                    if (g_frame_status_cache[i].refreshed_ns < slot->refreshed_ns) {
                        slot = &g_frame_status_cache[i];
                    }
                }
            }
            copy_frame_text(slot->guid, kReadTextCapacity, entry.guid);
            slot->epoch = 0;
            slot->refreshed_ns = 0;
            slot->count = 0;
            slot->read_ok = false;
        }

        const bool cached = slot->epoch == epoch && slot->refreshed_ns != 0 &&
            now >= slot->refreshed_ns && now - slot->refreshed_ns < kFrameStatusRefreshNs;
        if (!cached) {
            CharacterStatusList list{};
            read_character_statuses(epoch, entry.guid, list);
            slot->epoch = epoch;
            slot->refreshed_ns = now;
            slot->read_ok = list.status == CharacterNativeSnapshotStatus::Ok;
            slot->count = slot->read_ok ? list.count : 0;
            if (slot->read_ok) {
                for (std::uint32_t i = 0; i < list.count; ++i) {
                    copy_frame_text(slot->ids[i], kReadTextCapacity, list.ids[i]);
                }
            }
        }
        copy_cached_frame_statuses(*slot, entry);
    }
}

} // namespace

void read_party_frame(std::uint64_t epoch, const char* const* candidates,
    std::uint32_t count, PartyFrameResult& result) noexcept
{
    result = PartyFrameResult{};
    if (candidates == nullptr || count == 0) {
        return;
    }
    const char* const host = candidates[0];
    if (!valid_frame_guid(host)) {
        return;
    }
    const std::uint32_t limit = count < kPartyFrameLimit ? count : kPartyFrameLimit;
    const char* const names[kPartyFrameQueryCount] = {
        "CharacterIsPartyMember", "CharacterIsPlayer", "CharacterIsEnemy",
        "CharacterIsDead", "CharacterGetHitpointsPercentage",
        "CharacterGetArmorPercentage", "CharacterGetMagicArmorPercentage",
        "GetDistanceTo", "GetStatString",
    };
    const ReadQuerySpec* specs[kPartyFrameQueryCount]{};
    for (std::uint32_t i = 0; i < kPartyFrameQueryCount; ++i) {
        specs[i] = find_read_query(names[i]);
        if (specs[i] == nullptr) {
            return;
        }
    }

    try {
        for (std::uint32_t index = 0; index < limit; ++index) {
            const char* guid = candidates[index];
            if (!valid_frame_guid(guid)) {
                continue;
            }
            ReadRequest requests[kPartyFrameQueryCount]{};
            ReadResult results[kPartyFrameQueryCount]{};
            std::uint8_t fields[kPartyFrameQueryCount]{};
            std::uint32_t used = 0;
            const auto add = [&](std::uint8_t field, std::uint32_t spec_index,
                                 const char* first, const char* second) {
                ReadRequest& request = requests[used];
                request.query_index = specs[spec_index]->index;
                set_frame_input(request.inputs[0], first);
                if (second != nullptr) {
                    set_frame_input(request.inputs[1], second);
                }
                fields[used] = field;
                ++used;
            };
            add(0, 0, guid, nullptr);
            add(1, 1, guid, nullptr);
            if (index != 0) add(2, 2, host, guid);
            add(3, 3, guid, nullptr);
            add(4, 4, guid, nullptr);
            add(5, 5, guid, nullptr);
            add(6, 6, guid, nullptr);
            if (index != 0) add(7, 7, host, guid);
            add(8, 8, guid, nullptr);

            execute_read_batch(epoch, requests, used, results);
            PartyCharacterSample entry{};
            copy_frame_text(entry.guid, sizeof(entry.guid), guid);
            for (std::uint32_t i = 0; i < used; ++i) {
                const ReadResult& row = results[i];
                if (row.status != ReadStatus::Ok || !row.valid) {
                    continue;
                }
                switch (fields[i]) {
                case 0: entry.party_member = row.integer != 0; break;
                case 1: entry.player = row.integer != 0; break;
                case 2: entry.enemy = row.integer != 0; break;
                case 3: entry.dead = row.integer != 0; break;
                case 4:
                    entry.vitality_pct = row.real;
                    entry.vitality_valid = std::isfinite(row.real);
                    break;
                case 5:
                    entry.armor_pct = row.real;
                    entry.armor_valid = std::isfinite(row.real);
                    break;
                case 6:
                    entry.magic_armor_pct = row.real;
                    entry.magic_armor_valid = std::isfinite(row.real);
                    break;
                case 7:
                    entry.distance = row.real;
                    entry.distance_valid = std::isfinite(row.real);
                    break;
                case 8:
                    copy_frame_text(entry.name, sizeof(entry.name), row.text);
                    break;
                default:
                    break;
                }
            }
            if (index == 0) {
                entry.party_member = true;
                entry.player = true;
                entry.enemy = false;
                entry.distance = 0;
                entry.distance_valid = true;
            }
            read_character_vitals(guid, entry.vitals);
            if (!(entry.vitality_valid || entry.party_member || entry.player ||
                  entry.enemy || entry.dead || entry.vitals.valid)) {
                continue;
            }
            result.characters[result.count++] = entry;
        }
        if (result.count > 1) {
            std::sort(result.characters, result.characters + result.count, frame_before);
        }
        attach_nearby_statuses(epoch, result);
    } catch (...) {
        result = PartyFrameResult{};
    }
}


void read_character_skills(std::uint64_t epoch, const char* guid,
    CharacterNativeSnapshotResult& result) noexcept
{
    (void)epoch; // The observer checks this epoch again under its admission lock.
    result.status = CharacterNativeSnapshotStatus::NotRead;
    result.skill_count = 0;
    result.status_count = 0;
    result.skill_manager_present = false;
    result.status_manager_present = false;
    result.vitality_current = 0;
    result.vitality_max = 0;
    result.physical_armor_current = 0;
    result.physical_armor_max = 0;
    result.magic_armor_current = 0;
    result.magic_armor_max = 0;

    if (guid == nullptr || guid[0] == '\0' ||
        !has_bounded_terminator(guid, kReadTextCapacity)) {
        result.status = CharacterNativeSnapshotStatus::InvalidRequest;
        return;
    }
    char guid_copy[kReadTextCapacity]{};
    std::size_t guid_length = 0;
    while (guid_length < kReadTextCapacity && guid[guid_length] != '\0') {
        ++guid_length;
    }
    std::memcpy(guid_copy, guid, guid_length + 1);

    try {
        const NativeApi& api = native_api();
        if (!has_character_read_symbols(api)) {
            result.status = CharacterNativeSnapshotStatus::MissingSymbols;
            return;
        }
        void* osiris = api.get_osiris_object();
        if (osiris == nullptr) {
            result.status = CharacterNativeSnapshotStatus::OsirisUnavailable;
            return;
        }
        if (api.no_story_loaded(osiris)) {
            result.status = CharacterNativeSnapshotStatus::StoryNotLoaded;
            return;
        }

        CharacterNativeFunctions functions{};
        if (!resolve_character_native_functions(functions)) {
            result.status = CharacterNativeSnapshotStatus::UnsupportedImage;
            return;
        }

        const long system_page_size = ::sysconf(_SC_PAGESIZE);
        if (system_page_size <= 0) {
            result.status = CharacterNativeSnapshotStatus::UnsupportedImage;
            return;
        }
        const std::size_t page_size = static_cast<std::size_t>(system_page_size);
        NativeValue character_value{};
        character_value.guid = guid_copy;
        void* character = functions.resolve_character(&character_value, 0);
        if (character == nullptr) {
            result.status = CharacterNativeSnapshotStatus::CharacterUnavailable;
            return;
        }
        const std::uintptr_t character_address =
            reinterpret_cast<std::uintptr_t>(character);
        if (!is_native_pointer_aligned(character_address)) {
            result.status = CharacterNativeSnapshotStatus::InvalidValue;
            return;
        }

        std::uintptr_t stats = 0;
        if (!read_native_field(character_address, kCharacterStatsOffset, stats)) {
            result.status = CharacterNativeSnapshotStatus::InvalidValue;
            return;
        }
        if (stats == 0) {
            result.status = CharacterNativeSnapshotStatus::StatsUnavailable;
            return;
        }
        if (!is_native_pointer_aligned(stats)) {
            result.status = CharacterNativeSnapshotStatus::InvalidValue;
            return;
        }

        // This is the same max-vitality getter used by the installed percentage
        // query. It may refresh the engine's derived cache when its validity bit is clear.
        result.vitality_max = functions.get_max_vitality(character);
        if (!read_native_field(character_address, kCharacterStatsOffset, stats)) {
            result.status = CharacterNativeSnapshotStatus::InvalidValue;
            return;
        }
        if (stats == 0) {
            result.status = CharacterNativeSnapshotStatus::StatsUnavailable;
            return;
        }
        if (!is_native_pointer_aligned(stats) ||
            !read_native_field(stats, kCurrentVitalityOffset, result.vitality_current) ||
            !read_native_field(stats, kCurrentPhysicalArmorOffset,
                result.physical_armor_current) ||
            !read_native_field(stats, kCurrentMagicArmorOffset,
                result.magic_armor_current) ||
            !read_native_field(stats, kMaxPhysicalArmorOffset,
                result.physical_armor_max) ||
            !read_native_field(stats, kMaxMagicArmorOffset,
                result.magic_armor_max)) {
            result.status = CharacterNativeSnapshotStatus::InvalidValue;
            return;
        }

        CharacterNativeSnapshotStatus snapshot_status = read_native_skills(
            character_address, page_size, result);
        if (snapshot_status != CharacterNativeSnapshotStatus::Ok) {
            result.status = snapshot_status;
            return;
        }
        snapshot_status = read_native_statuses(character_address, page_size, result);
        if (snapshot_status != CharacterNativeSnapshotStatus::Ok) {
            result.status = snapshot_status;
            return;
        }
        result.status = CharacterNativeSnapshotStatus::Ok;
    } catch (...) {
        result.status = CharacterNativeSnapshotStatus::NativeException;
    }
}

namespace {
// Reused across calls because callers hold the observer admission lock; a stack
// copy of CharacterNativeSnapshotResult would cost about 70 KiB per refresh.
CharacterNativeSnapshotResult g_frame_status_scratch;
} // namespace

void read_character_statuses(std::uint64_t epoch, const char* guid,
    CharacterStatusList& result) noexcept
{
    (void)epoch; // The caller owns the epoch check, as with the other readers.
    result = CharacterStatusList{};
    if (guid == nullptr || guid[0] == '\0' ||
        !has_bounded_terminator(guid, kReadTextCapacity)) {
        result.status = CharacterNativeSnapshotStatus::InvalidRequest;
        return;
    }
    char guid_copy[kReadTextCapacity]{};
    std::size_t guid_length = 0;
    while (guid_length < kReadTextCapacity && guid[guid_length] != '\0') {
        ++guid_length;
    }
    std::memcpy(guid_copy, guid, guid_length + 1);

    try {
        const NativeApi& api = native_api();
        if (!has_character_read_symbols(api)) {
            result.status = CharacterNativeSnapshotStatus::MissingSymbols;
            return;
        }
        void* osiris = api.get_osiris_object();
        if (osiris == nullptr) {
            result.status = CharacterNativeSnapshotStatus::OsirisUnavailable;
            return;
        }
        if (api.no_story_loaded(osiris)) {
            result.status = CharacterNativeSnapshotStatus::StoryNotLoaded;
            return;
        }
        CharacterNativeFunctions functions{};
        if (!resolve_character_native_functions(functions)) {
            result.status = CharacterNativeSnapshotStatus::UnsupportedImage;
            return;
        }
        const long system_page_size = ::sysconf(_SC_PAGESIZE);
        if (system_page_size <= 0) {
            result.status = CharacterNativeSnapshotStatus::UnsupportedImage;
            return;
        }
        const std::size_t page_size = static_cast<std::size_t>(system_page_size);
        NativeValue character_value{};
        character_value.guid = guid_copy;
        void* character = functions.resolve_character(&character_value, 0);
        if (character == nullptr) {
            result.status = CharacterNativeSnapshotStatus::CharacterUnavailable;
            return;
        }
        const std::uintptr_t character_address =
            reinterpret_cast<std::uintptr_t>(character);
        if (!is_native_pointer_aligned(character_address)) {
            result.status = CharacterNativeSnapshotStatus::InvalidValue;
            return;
        }

        g_frame_status_scratch.status_count = 0;
        g_frame_status_scratch.status_manager_present = false;
        const CharacterNativeSnapshotStatus status =
            read_native_statuses(character_address, page_size, g_frame_status_scratch);
        result.manager_present = g_frame_status_scratch.status_manager_present;
        if (status != CharacterNativeSnapshotStatus::Ok) {
            result.status = status;
            return;
        }
        const std::uint32_t copy_count = g_frame_status_scratch.status_count < kFrameStatusLimit
            ? g_frame_status_scratch.status_count : kFrameStatusLimit;
        for (std::uint32_t i = 0; i < copy_count; ++i) {
            std::memcpy(result.ids[i], g_frame_status_scratch.statuses[i].id,
                kReadTextCapacity);
        }
        result.count = copy_count;
        result.status = CharacterNativeSnapshotStatus::Ok;
    } catch (...) {
        result.status = CharacterNativeSnapshotStatus::NativeException;
    }
}

CharacterNativeSnapshotStatus read_character_vitals(const char* guid,
    CharacterVitals& result) noexcept
{
    result = CharacterVitals{};
    if (guid == nullptr || guid[0] == '\0' ||
        !has_bounded_terminator(guid, kReadTextCapacity)) {
        return CharacterNativeSnapshotStatus::InvalidRequest;
    }
    char guid_copy[kReadTextCapacity]{};
    std::size_t guid_length = 0;
    while (guid_length < kReadTextCapacity && guid[guid_length] != '\0') {
        ++guid_length;
    }
    std::memcpy(guid_copy, guid, guid_length + 1);

    try {
        const NativeApi& api = native_api();
        if (!has_character_read_symbols(api)) {
            return CharacterNativeSnapshotStatus::MissingSymbols;
        }
        void* osiris = api.get_osiris_object();
        if (osiris == nullptr) {
            return CharacterNativeSnapshotStatus::OsirisUnavailable;
        }
        if (api.no_story_loaded(osiris)) {
            return CharacterNativeSnapshotStatus::StoryNotLoaded;
        }
        CharacterNativeFunctions functions{};
        if (!resolve_character_native_functions(functions)) {
            return CharacterNativeSnapshotStatus::UnsupportedImage;
        }
        NativeValue character_value{};
        character_value.guid = guid_copy;
        void* character = functions.resolve_character(&character_value, 0);
        if (character == nullptr) {
            return CharacterNativeSnapshotStatus::CharacterUnavailable;
        }
        const std::uintptr_t character_address =
            reinterpret_cast<std::uintptr_t>(character);
        if (!is_native_pointer_aligned(character_address)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }
        std::uintptr_t stats = 0;
        if (!read_native_field(character_address, kCharacterStatsOffset, stats)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }
        if (stats == 0) {
            return CharacterNativeSnapshotStatus::StatsUnavailable;
        }
        if (!is_native_pointer_aligned(stats)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }
        result.vitality_max = functions.get_max_vitality(character);
        // The max-vitality getter may refresh the engine's derived cache.
        if (!read_native_field(character_address, kCharacterStatsOffset, stats)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }
        if (stats == 0) {
            return CharacterNativeSnapshotStatus::StatsUnavailable;
        }
        if (!is_native_pointer_aligned(stats) ||
            !read_native_field(stats, kCurrentVitalityOffset, result.vitality_current) ||
            !read_native_field(stats, kCurrentPhysicalArmorOffset,
                result.physical_armor_current) ||
            !read_native_field(stats, kCurrentMagicArmorOffset,
                result.magic_armor_current) ||
            !read_native_field(stats, kMaxPhysicalArmorOffset,
                result.physical_armor_max) ||
            !read_native_field(stats, kMaxMagicArmorOffset,
                result.magic_armor_max)) {
            return CharacterNativeSnapshotStatus::InvalidValue;
        }
        result.valid = true;
        return CharacterNativeSnapshotStatus::Ok;
    } catch (...) {
        return CharacterNativeSnapshotStatus::NativeException;
    }
}

const char* character_native_snapshot_status_name(
    CharacterNativeSnapshotStatus status) noexcept
{
    switch (status) {
    case CharacterNativeSnapshotStatus::NotRead: return "NotRead";
    case CharacterNativeSnapshotStatus::Ok: return "Ok";
    case CharacterNativeSnapshotStatus::InvalidRequest: return "InvalidRequest";
    case CharacterNativeSnapshotStatus::MissingSymbols: return "MissingSymbols";
    case CharacterNativeSnapshotStatus::UnsupportedImage: return "UnsupportedImage";
    case CharacterNativeSnapshotStatus::OsirisUnavailable: return "OsirisUnavailable";
    case CharacterNativeSnapshotStatus::StoryNotLoaded: return "StoryNotLoaded";
    case CharacterNativeSnapshotStatus::CharacterUnavailable: return "CharacterUnavailable";
    case CharacterNativeSnapshotStatus::StatsUnavailable: return "StatsUnavailable";
    case CharacterNativeSnapshotStatus::SkillManagerUnavailable: return "SkillManagerUnavailable";
    case CharacterNativeSnapshotStatus::InvalidValue: return "InvalidValue";
    case CharacterNativeSnapshotStatus::OutputTooLong: return "OutputTooLong";
    case CharacterNativeSnapshotStatus::CapacityExceeded: return "CapacityExceeded";
    case CharacterNativeSnapshotStatus::NativeException: return "NativeException";
    case CharacterNativeSnapshotStatus::LifecycleChanged: return "LifecycleChanged";
    }
    return "Unknown";
}

void read_inventory_contents(std::uint64_t epoch, const char* holder_guid,
    CharacterInventorySnapshotResult& result) noexcept
{
    (void)epoch; // The observer rechecks the epoch under its admission lock.
    result.status = NativeInventorySnapshotStatus::NotRead;
    result.item_count = 0;
    result.inventory_present = false;
    result.complete = false;
    if (holder_guid == nullptr || holder_guid[0] == '\0' ||
        !has_bounded_terminator(holder_guid, kReadTextCapacity)) {
        result.status = NativeInventorySnapshotStatus::InvalidRequest;
        return;
    }
    char guid_copy[kReadTextCapacity]{};
    std::size_t guid_length = 0;
    while (guid_length < kReadTextCapacity && holder_guid[guid_length] != '\0') {
        ++guid_length;
    }
    std::memcpy(guid_copy, holder_guid, guid_length + 1);

    try {
        const NativeApi& api = native_api();
        if (!has_character_read_symbols(api)) {
            result.status = NativeInventorySnapshotStatus::MissingSymbols;
            return;
        }
        void* osiris = api.get_osiris_object();
        if (osiris == nullptr) {
            result.status = NativeInventorySnapshotStatus::OsirisUnavailable;
            return;
        }
        if (api.no_story_loaded(osiris)) {
            result.status = NativeInventorySnapshotStatus::StoryNotLoaded;
            return;
        }

        NativeInventoryFunctions functions{};
        if (!resolve_native_inventory_functions(functions)) {
            result.status = NativeInventorySnapshotStatus::UnsupportedImage;
            return;
        }

        NativeValue holder_value{};
        holder_value.guid = guid_copy;
        void* holder = functions.resolve_character(&holder_value, 0);
        std::uintptr_t sentinel_slot = 0;
        if (holder == nullptr) {
            holder = functions.resolve_item(&holder_value, 0);
            sentinel_slot = functions.item_inventory_sentinel_slot;
        }
        if (holder == nullptr) {
            result.status = NativeInventorySnapshotStatus::HolderUnavailable;
            return;
        }
        const std::uintptr_t holder_address =
            reinterpret_cast<std::uintptr_t>(holder);
        if (!is_native_pointer_aligned(holder_address)) {
            result.status = NativeInventorySnapshotStatus::InvalidValue;
            return;
        }

        std::uintptr_t inventory = 0;
        const NativeInventorySnapshotStatus inventory_status =
            resolve_inventory_handle(holder_address, functions.inventory_factory_pointer_slot,
                                     sentinel_slot, inventory);
        if (inventory_status != NativeInventorySnapshotStatus::Ok) {
            result.status = inventory_status;
            return;
        }
        result.inventory_present = true;

        std::uintptr_t item_handles = 0;
        std::uint32_t slot_count = 0;
        if (!read_native_field(inventory, kInventoryItemsOffset, item_handles) ||
            !read_native_field(inventory, kInventoryItemCountOffset, slot_count)) {
            result.status = NativeInventorySnapshotStatus::InvalidValue;
            return;
        }
        if (slot_count > kMaxInventoryArraySlots) {
            result.status = NativeInventorySnapshotStatus::CapacityExceeded;
            return;
        }
        if (slot_count == 0) {
            result.complete = true;
            result.status = NativeInventorySnapshotStatus::Ok;
            return;
        }
        if (!is_native_pointer_aligned(item_handles)) {
            result.status = NativeInventorySnapshotStatus::InvalidValue;
            return;
        }

        const long system_page_size = ::sysconf(_SC_PAGESIZE);
        if (system_page_size <= 0) {
            result.status = NativeInventorySnapshotStatus::UnsupportedImage;
            return;
        }
        const std::size_t page_size = static_cast<std::size_t>(system_page_size);
        std::uintptr_t world_owner = 0;
        std::uintptr_t entity_world = 0;
        std::uint64_t item_component_type = 0;
        if (!read_native_value(functions.world_owner_pointer_slot, world_owner) ||
            !is_native_pointer_aligned(world_owner) ||
            !read_native_field(world_owner, kWorldOwnerEntityWorldOffset, entity_world) ||
            !is_native_pointer_aligned(entity_world) ||
            !read_native_value(functions.item_component_type_slot,
                item_component_type)) {
            result.status = NativeInventorySnapshotStatus::InvalidValue;
            return;
        }

        std::uintptr_t component_entries = 0;
        std::uint32_t component_count = 0;
        if (!read_native_field(entity_world, kEntityWorldComponentsOffset,
                component_entries) ||
            !read_native_field(entity_world, kEntityWorldComponentsCountOffset,
                component_count) ||
            !is_native_pointer_aligned(component_entries) ||
            item_component_type >= component_count) {
            result.status = NativeInventorySnapshotStatus::InvalidValue;
            return;
        }
        const std::size_t component_entry_offset =
            static_cast<std::size_t>(item_component_type) * kEntityComponentEntrySize;
        std::uintptr_t component_entry = 0;
        std::uintptr_t component_pool = 0;
        std::uintptr_t component_vtable = 0;
        std::uintptr_t find_component = 0;
        if (!add_native_offset(component_entries, component_entry_offset,
                component_entry) ||
            !read_native_field(component_entry, kEntityComponentPoolOffset,
                component_pool) ||
            !is_native_pointer_aligned(component_pool) ||
            !read_native_value(component_pool, component_vtable) ||
            !is_native_pointer_aligned(component_vtable) ||
            !read_native_field(component_vtable, kComponentPoolLookupVtableOffset,
                find_component) ||
            find_component == 0) {
            result.status = NativeInventorySnapshotStatus::InvalidValue;
            return;
        }

        for (std::uint32_t i = 0; i < slot_count; ++i) {
            const std::size_t handle_offset = static_cast<std::size_t>(i) *
                sizeof(std::uint64_t);
            std::uintptr_t handle_address = 0;
            std::uint64_t handle = 0;
            if (!add_native_offset(item_handles, handle_offset, handle_address) ||
                !read_native_value(handle_address, handle)) {
                result.status = NativeInventorySnapshotStatus::InvalidValue;
                return;
            }
            const std::uint64_t salt =
                (handle >> 32) & kInventoryHandleSaltMask;
            if (handle == 0 || salt == 0) {
                continue;
            }

            NativeComponentLookup lookup{};
            lookup.component_type = item_component_type;
            lookup.handle = handle;
            void* component_base = functions.resolve_component_by_handle(
                reinterpret_cast<const void*>(entity_world), &lookup);
            const std::uintptr_t component_address =
                reinterpret_cast<std::uintptr_t>(component_base);
            if (component_base == nullptr) {
                continue; // The native iterator also skips stale or mismatched handles.
            }
            if (component_address < kInventoryItemBaseAdjustment ||
                !is_native_pointer_aligned(component_address)) {
                result.status = NativeInventorySnapshotStatus::InvalidValue;
                return;
            }
            const std::uintptr_t item = component_address -
                kInventoryItemBaseAdjustment;
            if (result.item_count == kNativeInventoryItemLimit) {
                result.status = NativeInventorySnapshotStatus::CapacityExceeded;
                return;
            }
            NativeInventoryItemSnapshot& entry = result.items[result.item_count];
            entry.id[0] = '\0';
            const NativeInventorySnapshotStatus copy_status = copy_inventory_item_guid(
                item, entry.id, page_size);
            if (copy_status != NativeInventorySnapshotStatus::Ok) {
                result.status = copy_status;
                return;
            }
            if (entry.id[0] == '\0') {
                result.status = NativeInventorySnapshotStatus::InvalidValue;
                return;
            }
            ++result.item_count;
        }

        result.complete = true;
        result.status = NativeInventorySnapshotStatus::Ok;
    } catch (...) {
        result.status = NativeInventorySnapshotStatus::NativeException;
    }
}

// ---------------------------------------------------------------------------
// Component-pool enumeration
// ---------------------------------------------------------------------------
namespace {

constexpr std::size_t kPoolEntryPool = 0;
constexpr std::uint32_t kPoolSlotLimit = 200000;
constexpr std::uint32_t kPoolSampleLimit = 8;
constexpr std::size_t kPoolComponentTypeOffset = 0x10;   // ComponentHandle type
constexpr std::size_t kPoolObjectAdjustment = 8;         // BaseComponent* -> object
constexpr std::size_t kPoolGuidOffsets[] = {0x28, 0x30, 0x20};
// Server and client enumerations differ; these are where Character sits in each
// (ositools Enumerations.inl).  They are only a fast path: the host GUID decides.
constexpr std::uint32_t kPoolPreferredIndices[] = {14, 24};

struct PoolLayout {
    std::size_t data_offset{0};
    std::size_t size_offset{0};
    std::uint32_t slots{0};
    bool valid{false};
};

bool is_uuid_text(const char* text, std::size_t length) noexcept
{
    if (length < 32 || length >= kReadTextCapacity) return false;
    std::size_t dashes = 0;
    for (std::size_t index = 0; index < length; ++index) {
        const char c = text[index];
        if (c == '-') { ++dashes; continue; }
        const bool hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') ||
                         (c >= 'A' && c <= 'F');
        if (!hex) return false;
    }
    return dashes >= 4;
}

// FixedString is one pointer to the characters; its metadata starts 16 bytes
// earlier and carries a uint16 length at -8 (BaseString.h).  Reading the length
// first keeps a wild pointer from being followed for 256 bytes.
bool read_fixed_uuid(std::uintptr_t owner, std::size_t offset,
    char out[kReadTextCapacity]) noexcept
{
    std::uintptr_t text = 0;
    if (!read_native_field(owner, offset, text) || !is_native_pointer_aligned(text)) {
        return false;
    }
    std::uint16_t length = 0;
    if (!read_native_value(text - 8, length)) return false;
    if (length < 32 || length >= kReadTextCapacity) return false;
    char buffer[kReadTextCapacity]{};
    if (!read_native_memory(text, buffer, length)) return false;
    buffer[length] = '\0';
    if (!is_uuid_text(buffer, length)) return false;
    std::memcpy(out, buffer, length + 1);
    return true;
}

bool read_component_guid(std::uintptr_t component,
    char out[kReadTextCapacity]) noexcept
{
    if (component <= kPoolObjectAdjustment) return false;
    const std::uintptr_t object = component - kPoolObjectAdjustment;
    for (std::size_t offset : kPoolGuidOffsets) {
        if (read_fixed_uuid(object, offset, out)) return true;
    }
    return false;
}

// Try the plausible (data, size) pairs and accept only the one where every
// sampled component says it belongs to this very pool.
PoolLayout probe_pool_layout(std::uintptr_t pool, std::uint32_t index) noexcept
{
    const struct { std::size_t data, size; } candidates[] = {
        {0x10, 0x1c}, {0x10, 0x18}, {0x8, 0x14}, {0x8, 0xc},
    };
    PoolLayout best{};
    for (const auto& candidate : candidates) {
        std::uintptr_t data = 0;
        std::uint32_t slots = 0;
        if (!read_native_field(pool, candidate.data, data) ||
            !is_native_pointer_aligned(data) ||
            !read_native_field(pool, candidate.size, slots)) {
            continue;
        }
        if (slots == 0 || slots > kPoolSlotLimit) continue;
        std::uintptr_t first = 0;
        if (!read_native_value(data, first)) continue;
        std::uint32_t sampled = 0;
        std::uint32_t matching = 0;
        const std::uint32_t limit = slots < kPoolSampleLimit ? slots : kPoolSampleLimit;
        for (std::uint32_t slot = 0; slot < limit; ++slot) {
            std::uintptr_t component = 0;
            if (!read_native_field(data, static_cast<std::size_t>(slot) * sizeof(std::uintptr_t),
                    component)) {
                break;
            }
            if (!is_native_pointer_aligned(component)) continue;
            std::uint64_t type = 0;
            if (!read_native_field(component, kPoolComponentTypeOffset, type)) continue;
            ++sampled;
            if (type == index) ++matching;
        }
        const bool valid = sampled > 0 && matching == sampled;
        if (valid) {
            return PoolLayout{candidate.data, candidate.size, slots, true};
        }
        if (!best.valid && sampled > 0 && matching * 100 >= sampled * 80) {
            best = PoolLayout{candidate.data, candidate.size, slots, false};
        }
    }
    return best;
}

struct PoolScan {
    std::uint32_t components{0};
    std::uint32_t guids{0};
    std::size_t layout_data{0};
    std::size_t layout_size{0};
};

// Read every component pointer of one pool once, decoding the GUIDs it can.
PoolScan scan_pool(std::uintptr_t pool, std::uint32_t index,
    const PoolLayout& layout, char (*guids)[kReadTextCapacity],
    std::uint32_t limit) noexcept
{
    PoolScan scan{};
    if (!layout.valid) return scan;
    std::uintptr_t data = 0;
    if (!read_native_field(pool, layout.data_offset, data) ||
        !is_native_pointer_aligned(data)) {
        return scan;
    }
    scan.layout_data = layout.data_offset;
    scan.layout_size = layout.size_offset;
    for (std::uint32_t slot = 0; slot < layout.slots; ++slot) {
        std::uintptr_t component = 0;
        if (!read_native_field(data, static_cast<std::size_t>(slot) * sizeof(std::uintptr_t),
                component)) {
            return scan;
        }
        if (!is_native_pointer_aligned(component)) continue;
        std::uint64_t type = 0;
        if (!read_native_field(component, kPoolComponentTypeOffset, type)) continue;
        if (type != index) continue;
        ++scan.components;
        if (scan.guids < limit && read_component_guid(component, guids[scan.guids])) {
            ++scan.guids;
        }
    }
    return scan;
}

bool pool_has_guid(char (*guids)[kReadTextCapacity], std::uint32_t count,
    const char* wanted) noexcept
{
    for (std::uint32_t index = 0; index < count; ++index) {
        if (std::strcmp(guids[index], wanted) == 0) return true;
    }
    return false;
}

struct SinglePass {
    CharacterPoolStatus status{CharacterPoolStatus::HostNotFound};
    std::uint32_t capacity{0};
    std::uint32_t pool_index{0};
    std::uint32_t pools_valid{0};
    std::uint32_t components{0};
    std::uint32_t guids{0};
};

// One sweep: find the pool that contains the host character and keep its GUIDs.
SinglePass sweep_world(std::uintptr_t entity_world, const char* host_guid,
    char (*guids)[kReadTextCapacity], std::uint32_t limit) noexcept
{
    SinglePass pass{};
    std::uintptr_t entries = 0;
    std::uint32_t capacity = 0;
    if (!read_native_field(entity_world, kEntityWorldComponentsOffset, entries) ||
        !is_native_pointer_aligned(entries) ||
        !read_native_field(entity_world, kEntityWorldComponentsCountOffset, capacity)) {
        pass.status = CharacterPoolStatus::PoolUnreadable;
        return pass;
    }
    if (capacity == 0 || capacity > 256) {
        pass.status = CharacterPoolStatus::PoolUnreadable;
        return pass;
    }
    pass.capacity = capacity;
    auto inspect = [&](std::uint32_t index) -> PoolScan {
        std::uintptr_t entry = 0;
        std::uintptr_t pool = 0;
        if (!add_native_offset(entries,
                static_cast<std::size_t>(index) * kEntityComponentEntrySize, entry) ||
            !read_native_field(entry, kPoolEntryPool, pool) ||
            !is_native_pointer_aligned(pool)) {
            return PoolScan{};
        }
        const PoolLayout layout = probe_pool_layout(pool, index);
        if (!layout.valid) return PoolScan{};
        return scan_pool(pool, index, layout, guids, limit);
    };
    // Fast path: the two indices Character uses in the server/client enums.
    for (std::uint32_t index : kPoolPreferredIndices) {
        if (index >= capacity) continue;
        const PoolScan scan = inspect(index);
        if (scan.components == 0) continue;
        ++pass.pools_valid;
        if (pool_has_guid(guids, scan.guids, host_guid)) {
            pass.status = CharacterPoolStatus::Ok;
            pass.pool_index = index;
            pass.components = scan.components;
            pass.guids = scan.guids;
            return pass;
        }
    }
    // Fallback: whoever holds the host.  Costs one layout probe per pool but is
    // bounded by the component capacity (33 or 38 on this build).
    for (std::uint32_t index = 0; index < capacity; ++index) {
        bool preferred = false;
        for (std::uint32_t known : kPoolPreferredIndices) preferred = preferred || known == index;
        if (preferred) continue;
        const PoolScan scan = inspect(index);
        if (scan.components == 0) continue;
        ++pass.pools_valid;
        if (pool_has_guid(guids, scan.guids, host_guid)) {
            pass.status = CharacterPoolStatus::Ok;
            pass.pool_index = index;
            pass.components = scan.components;
            pass.guids = scan.guids;
            return pass;
        }
    }
    pass.status = CharacterPoolStatus::HostNotFound;
    return pass;
}

}  // namespace

const char* character_pool_status_name(CharacterPoolStatus status) noexcept
{
    switch (status) {
    case CharacterPoolStatus::NotRead: return "NotRead";
    case CharacterPoolStatus::Ok: return "Ok";
    case CharacterPoolStatus::UnsupportedImage: return "UnsupportedImage";
    case CharacterPoolStatus::WorldUnavailable: return "WorldUnavailable";
    case CharacterPoolStatus::PoolUnreadable: return "PoolUnreadable";
    case CharacterPoolStatus::HostNotFound: return "HostNotFound";
    case CharacterPoolStatus::Unstable: return "Unstable";
    case CharacterPoolStatus::CapacityExceeded: return "CapacityExceeded";
    }
    return "Unknown";
}

void read_character_pool(const char* host_guid, CharacterPoolResult& result) noexcept
{
    result.status = CharacterPoolStatus::NotRead;
    result.guid_count = 0;
    result.pool_components = 0;
    result.component_capacity = 0;
    result.pool_index = 0;
    result.pools_valid = 0;
    result.stable_passes = 0;
    result.host_found = false;
    if (host_guid == nullptr || host_guid[0] == '\0' ||
        !has_bounded_terminator(host_guid, kReadTextCapacity)) {
        result.status = CharacterPoolStatus::UnsupportedImage;
        return;
    }
#if defined(__x86_64__)
    struct timespec started {};
    clock_gettime(CLOCK_MONOTONIC, &started);
    NativeInventoryFunctions functions{};
    if (!resolve_native_inventory_functions(functions)) {
        result.status = CharacterPoolStatus::UnsupportedImage;
        return;
    }
    struct Reads {
        std::uintptr_t world_owner{0};
        std::uintptr_t entity_world{0};
    } reads{};
    if (!read_native_value(functions.world_owner_pointer_slot, reads.world_owner) ||
        !is_native_pointer_aligned(reads.world_owner) ||
        !read_native_field(reads.world_owner, kWorldOwnerEntityWorldOffset,
            reads.entity_world) ||
        !is_native_pointer_aligned(reads.entity_world)) {
        result.status = CharacterPoolStatus::WorldUnavailable;
        return;
    }
    read_character_pool_at(reads.entity_world, host_guid, result);
    struct timespec finished {};
    clock_gettime(CLOCK_MONOTONIC, &finished);
    result.duration_ms = ((double)(finished.tv_sec - started.tv_sec) * 1000.0) +
        ((double)(finished.tv_nsec - started.tv_nsec) / 1e6);
#else
    result.status = CharacterPoolStatus::UnsupportedImage;
#endif
}

void read_character_pool_at(std::uintptr_t entity_world, const char* host_guid,
    CharacterPoolResult& result) noexcept
{
    if (entity_world == 0 || host_guid == nullptr || host_guid[0] == '\0') {
        result.status = CharacterPoolStatus::WorldUnavailable;
        return;
    }
    char (*guids)[kReadTextCapacity] = result.guids;
    const SinglePass first = sweep_world(entity_world, host_guid, guids,
        kCharacterPoolLimit);
    result.component_capacity = first.capacity;
    result.pools_valid = first.pools_valid;
    if (first.status != CharacterPoolStatus::Ok) {
        result.status = first.status;
        return;
    }
    // Second read: a pool that grows between the passes would give a partial
    // list, so the two must agree on pool and count before anything is believed.
    char (*second)[kReadTextCapacity] = nullptr;
    std::unique_ptr<char[][kReadTextCapacity]> extra(
        new (std::nothrow) char[kCharacterPoolLimit][kReadTextCapacity]);
    if (extra == nullptr) {
        result.status = CharacterPoolStatus::CapacityExceeded;
        return;
    }
    second = extra.get();
    const SinglePass again = sweep_world(entity_world, host_guid, second,
        kCharacterPoolLimit);
    if (again.status != CharacterPoolStatus::Ok || again.pool_index != first.pool_index ||
        again.components != first.components) {
        result.status = CharacterPoolStatus::Unstable;
        result.pool_index = first.pool_index;
        result.pool_components = first.components;
        return;
    }
    result.stable_passes = 2;
    result.status = CharacterPoolStatus::Ok;
    result.pool_index = first.pool_index;
    result.pool_components = first.components;
    result.guid_count = first.guids;
    result.host_found = pool_has_guid(guids, first.guids, host_guid);
}

const char* native_inventory_snapshot_status_name(
    NativeInventorySnapshotStatus status) noexcept
{
    switch (status) {
    case NativeInventorySnapshotStatus::NotRead: return "NotRead";
    case NativeInventorySnapshotStatus::Ok: return "Ok";
    case NativeInventorySnapshotStatus::InvalidRequest: return "InvalidRequest";
    case NativeInventorySnapshotStatus::MissingSymbols: return "MissingSymbols";
    case NativeInventorySnapshotStatus::UnsupportedImage: return "UnsupportedImage";
    case NativeInventorySnapshotStatus::OsirisUnavailable: return "OsirisUnavailable";
    case NativeInventorySnapshotStatus::StoryNotLoaded: return "StoryNotLoaded";
    case NativeInventorySnapshotStatus::HolderUnavailable: return "HolderUnavailable";
    case NativeInventorySnapshotStatus::InventoryUnavailable: return "InventoryUnavailable";
    case NativeInventorySnapshotStatus::InvalidValue: return "InvalidValue";
    case NativeInventorySnapshotStatus::OutputTooLong: return "OutputTooLong";
    case NativeInventorySnapshotStatus::CapacityExceeded: return "CapacityExceeded";
    case NativeInventorySnapshotStatus::NativeException: return "NativeException";
    case NativeInventorySnapshotStatus::LifecycleChanged: return "LifecycleChanged";
    }
    return "Unknown";
}

const char* read_status_name(ReadStatus status) noexcept
{
    switch (status) {
    case ReadStatus::NotRead: return "NotRead";
    case ReadStatus::Ok: return "Ok";
    case ReadStatus::InvalidRequest: return "InvalidRequest";
    case ReadStatus::MissingSymbols: return "MissingSymbols";
    case ReadStatus::OsirisUnavailable: return "OsirisUnavailable";
    case ReadStatus::StoryNotLoaded: return "StoryNotLoaded";
    case ReadStatus::MappingUnavailable: return "MappingUnavailable";
    case ReadStatus::QueryMissing: return "QueryMissing";
    case ReadStatus::AmbiguousMapping: return "AmbiguousMapping";
    case ReadStatus::QueryUnavailable: return "QueryUnavailable";
    case ReadStatus::QueryFailed: return "QueryFailed";
    case ReadStatus::UnexpectedOutputType: return "UnexpectedOutputType";
    case ReadStatus::InvalidValue: return "InvalidValue";
    case ReadStatus::OutputTooLong: return "OutputTooLong";
    case ReadStatus::NativeException: return "NativeException";
    case ReadStatus::LifecycleChanged: return "LifecycleChanged";
    }
    return "Unknown";
}

void execute_integer_sum(std::int32_t a, std::int32_t b, SumResult& result) noexcept
{
    result = SumResult{};

    const std::int64_t exact_sum = static_cast<std::int64_t>(a) +
        static_cast<std::int64_t>(b);
    if (exact_sum < std::numeric_limits<std::int32_t>::min() ||
        exact_sum > std::numeric_limits<std::int32_t>::max()) {
        result.status = SumStatus::InvalidOperands;
        return;
    }

    try {
        const NativeApi& api = native_api();
        if (!has_required_symbols(api)) {
            result.status = SumStatus::MissingSymbols;
            return;
        }

        void* osiris = api.get_osiris_object();
        if (osiris == nullptr) {
            result.status = SumStatus::OsirisUnavailable;
            return;
        }
        if (api.no_story_loaded(osiris)) {
            result.status = SumStatus::StoryNotLoaded;
            return;
        }

        DivQueryCallback query_callback = nullptr;
        const auto* div_bytes = static_cast<const std::byte*>(api.div_global);
        std::memcpy(&query_callback, div_bytes + kDivQueryCallbackOffset,
            sizeof(query_callback));
        if (query_callback == nullptr) {
            result.status = SumStatus::QueryUnavailable;
            return;
        }

        MappingInfo* mappings = nullptr;
        std::uint32_t mapping_count = 0;
        MappingOwner mapping_owner{api, osiris, mappings, mapping_count, result};
        api.get_function_mappings(osiris, &mappings, &mapping_count);
        result.mapping_count = mapping_count;
        if (mappings == nullptr) {
            result.status = SumStatus::MappingUnavailable;
            return;
        }

        const MappingInfo* integer_sum = nullptr;
        std::uint32_t integer_sum_matches = 0;
        for (std::uint32_t i = 0; i < mapping_count; ++i) {
            const MappingInfo& mapping = mappings[i];
            if (mapping.name != nullptr && mapping.num_params == kIntegerSumArity &&
                std::strcmp(mapping.name, "IntegerSum") == 0) {
                integer_sum = &mapping;
                ++integer_sum_matches;
            }
        }
        if (integer_sum_matches == 0) {
            result.status = SumStatus::IntegerSumMissing;
            return;
        }
        if (integer_sum_matches != 1) {
            result.status = SumStatus::IntegerSumAmbiguous;
            return;
        }
        result.function_id = integer_sum->id;
        mapping_owner.release();
        if (result.status == SumStatus::NativeException) {
            return;
        }

        ArgumentDesc first{};
        ArgumentDesc second{};
        ArgumentDesc output{};
        first.type_id = kIntegerType;
        first.value.integer = a;
        first.next = &second;
        second.type_id = kIntegerType;
        second.value.integer = b;
        second.next = &output;
        output.type_id = kIntegerType;
        output.value.integer = exact_sum == std::numeric_limits<std::int32_t>::min()
            ? std::numeric_limits<std::int32_t>::max()
            : std::numeric_limits<std::int32_t>::min();
        output.next = nullptr;

        result.query_called = true;
        result.query_handled = api.div_query(api.div_global, result.function_id, &first);
        result.output_type = output.type_id;
        std::memcpy(&result.output, &output.value, sizeof(result.output));

        if (!result.query_handled) {
            result.status = SumStatus::QueryFailed;
            return;
        }
        if (result.output_type != kIntegerType) {
            result.status = SumStatus::UnexpectedOutputType;
            return;
        }
        if (result.output != exact_sum) {
            result.status = SumStatus::WrongSum;
            return;
        }
        result.status = SumStatus::Ok;
    } catch (...) {
        result.status = SumStatus::NativeException;
    }
}

void read_host_player_state(std::uint64_t epoch, PlayerStateResult& result) noexcept
{
    result = PlayerStateResult{};

    try {
        const NativeApi& api = native_api();
        if (!has_required_symbols(api)) {
            result.status = PlayerStatus::MissingSymbols;
            return;
        }

        void* osiris = api.get_osiris_object();
        if (osiris == nullptr) {
            result.status = PlayerStatus::OsirisUnavailable;
            return;
        }
        if (api.no_story_loaded(osiris)) {
            result.status = PlayerStatus::StoryNotLoaded;
            return;
        }

        PlayerMappingCache& mappings = resolve_player_mappings(epoch, osiris, api);
        result.mapping_count = mappings.mapping_count;
        for (std::size_t i = 0; i < kPlayerQueryCount; ++i) {
            if (is_unique_mapping(mappings.queries[i])) {
                result.function_ids[i] = mappings.queries[i].id;
            }
        }
        if (mappings.mapping_status != PlayerStatus::Ok) {
            result.status = mappings.mapping_status;
            return;
        }

        DivQueryCallback query_callback = nullptr;
        const auto* div_bytes = static_cast<const std::byte*>(api.div_global);
        std::memcpy(&query_callback, div_bytes + kDivQueryCallbackOffset,
            sizeof(query_callback));
        if (query_callback == nullptr) {
            result.status = PlayerStatus::QueryUnavailable;
            return;
        }

        const PlayerStatus host_mapping_status = query_mapping_status(
            mappings.queries[0], PlayerStatus::HostUnavailable);
        if (host_mapping_status != PlayerStatus::Ok) {
            result.status = host_mapping_status;
            return;
        }

        ArgumentDesc host_output{};
        host_output.type_id = kCharacterGuidType;
        host_output.value.raw = 0;
        host_output.next = nullptr;
        ++result.queries_called;
        result.host_query_handled = api.div_query(
            api.div_global, mappings.queries[0].id, &host_output);
        result.guid_output_type = host_output.type_id;
        if (!result.host_query_handled) {
            result.status = PlayerStatus::HostUnavailable;
            return;
        }
        if (!copy_host_guid(host_output, result)) {
            return;
        }

        PlayerStatus vitality_status = query_mapping_status(
            mappings.queries[1], PlayerStatus::QueryUnavailable);
        if (vitality_status == PlayerStatus::Ok) {
            ArgumentDesc character{};
            ArgumentDesc percentage{};
            character.type_id = kCharacterGuidType;
            character.value.raw = static_cast<std::uint64_t>(
                reinterpret_cast<std::uintptr_t>(result.guid));
            character.next = &percentage;
            percentage.type_id = kRealType;
            percentage.value.real = std::numeric_limits<float>::quiet_NaN();
            percentage.next = nullptr;

            ++result.queries_called;
            const bool handled = api.div_query(
                api.div_global, mappings.queries[1].id, &character);
            if (!set_percent_result(percentage, handled, result.vitality)) {
                if (!handled) {
                    vitality_status = PlayerStatus::QueryFailed;
                } else if (percentage.type_id != kRealType) {
                    vitality_status = PlayerStatus::UnexpectedOutputType;
                } else {
                    vitality_status = PlayerStatus::InvalidValue;
                }
            }
        }

        if (is_unique_mapping(mappings.queries[2])) {
            ArgumentDesc character{};
            ArgumentDesc percentage{};
            character.type_id = kCharacterGuidType;
            character.value.raw = static_cast<std::uint64_t>(
                reinterpret_cast<std::uintptr_t>(result.guid));
            character.next = &percentage;
            percentage.type_id = kRealType;
            percentage.value.real = std::numeric_limits<float>::quiet_NaN();
            percentage.next = nullptr;

            ++result.queries_called;
            const bool handled = api.div_query(
                api.div_global, mappings.queries[2].id, &character);
            (void)set_percent_result(percentage, handled, result.armor);
        }

        if (is_unique_mapping(mappings.queries[3])) {
            ArgumentDesc character{};
            ArgumentDesc percentage{};
            character.type_id = kCharacterGuidType;
            character.value.raw = static_cast<std::uint64_t>(
                reinterpret_cast<std::uintptr_t>(result.guid));
            character.next = &percentage;
            percentage.type_id = kRealType;
            percentage.value.real = std::numeric_limits<float>::quiet_NaN();
            percentage.next = nullptr;

            ++result.queries_called;
            const bool handled = api.div_query(
                api.div_global, mappings.queries[3].id, &character);
            (void)set_percent_result(percentage, handled, result.magic_armor);
        }

        // Host identity and vitality are the required state. Armor fields
        // remain independently valid or invalid in their PercentValue records.
        result.status = vitality_status;
    } catch (...) {
        result.status = PlayerStatus::NativeException;
    }
}

const char* player_status_name(PlayerStatus status) noexcept
{
    switch (status) {
    case PlayerStatus::NotRead: return "NotRead";
    case PlayerStatus::Ok: return "Ok";
    case PlayerStatus::MissingSymbols: return "MissingSymbols";
    case PlayerStatus::OsirisUnavailable: return "OsirisUnavailable";
    case PlayerStatus::StoryNotLoaded: return "StoryNotLoaded";
    case PlayerStatus::MappingUnavailable: return "MappingUnavailable";
    case PlayerStatus::AmbiguousMapping: return "AmbiguousMapping";
    case PlayerStatus::HostUnavailable: return "HostUnavailable";
    case PlayerStatus::UnexpectedGuidType: return "UnexpectedGuidType";
    case PlayerStatus::InvalidGuid: return "InvalidGuid";
    case PlayerStatus::QueryUnavailable: return "QueryUnavailable";
    case PlayerStatus::QueryFailed: return "QueryFailed";
    case PlayerStatus::UnexpectedOutputType: return "UnexpectedOutputType";
    case PlayerStatus::InvalidValue: return "InvalidValue";
    case PlayerStatus::NativeException: return "NativeException";
    case PlayerStatus::LifecycleChanged: return "LifecycleChanged";
    }
    return "Unknown";
}

bool is_priority_player_event(std::uint64_t epoch, std::uint32_t event_id) noexcept
{
    const PlayerMappingCache& mappings = player_mapping_cache();
    if (!mappings.initialized || mappings.epoch != epoch ||
        mappings.mapping_status != PlayerStatus::Ok) {
        return false;
    }
    for (const CachedFunction& event : mappings.priority_events) {
        if (is_unique_mapping(event) && event.id == event_id) {
            return true;
        }
    }
    return false;
}

const char* sum_status_name(SumStatus status) noexcept
{
    switch (status) {
    case SumStatus::NotRun: return "NotRun";
    case SumStatus::Ok: return "Ok";
    case SumStatus::InvalidOperands: return "InvalidOperands";
    case SumStatus::MissingSymbols: return "MissingSymbols";
    case SumStatus::OsirisUnavailable: return "OsirisUnavailable";
    case SumStatus::StoryNotLoaded: return "StoryNotLoaded";
    case SumStatus::MappingUnavailable: return "MappingUnavailable";
    case SumStatus::IntegerSumMissing: return "IntegerSumMissing";
    case SumStatus::IntegerSumAmbiguous: return "IntegerSumAmbiguous";
    case SumStatus::QueryUnavailable: return "QueryUnavailable";
    case SumStatus::QueryFailed: return "QueryFailed";
    case SumStatus::UnexpectedOutputType: return "UnexpectedOutputType";
    case SumStatus::WrongSum: return "WrongSum";
    case SumStatus::NativeException: return "NativeException";
    case SumStatus::LifecycleChanged: return "LifecycleChanged";
    }
    return "Unknown";
}

} // namespace dos2live
