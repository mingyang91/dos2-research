#import <Foundation/Foundation.h>
#import <CoreFoundation/CoreFoundation.h>

#include "live_api.h"

#include <atomic>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cmath>
#include <limits>
#include <memory>
#include <new>

#include <cstddef>

// Explicit asm labels use the full Mach-O symbol spelling. Calls from this
// interposing image bind to the linked originals rather than a dlsym result.
extern "C" std::int32_t dos2_native_event(void*, std::uint32_t, void*)
    __asm("__ZN7COsiris5EventEjP16COsiArgumentDesc");
extern "C" bool dos2_native_load(void*, void*)
    __asm("__ZN7COsiris4LoadER12COsiSmartBuf");
extern "C" bool dos2_native_init_game(void*)
    __asm("__ZN7COsiris8InitGameEv");
extern "C" void dos2_native_delete_all_data(void*, bool)
    __asm("__ZN7COsiris13DeleteAllDataEb");
extern "C" void dos2_native_delete_osiris()
    __asm("__ZN7COsiris18DeleteOsirisObjectEv");

#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

namespace {

// Verified on the installed x86_64 build: Event returns int32_t and takes
// (uint32_t, COsiArgumentDesc*); Load returns bool and takes COsiSmartBuf&;
// InitGame returns bool; DeleteAllData returns void and takes bool.

constexpr std::size_t kRingCapacity = 4096;
constexpr std::size_t kPlayerLogCapacity = 64;
constexpr std::size_t kArgumentTypeLimit = 16;
constexpr std::size_t kRequestIdCapacity = 65;
constexpr std::size_t kLogPathCapacity = 4096;
constexpr std::size_t kSocketPathCapacity = sizeof(((sockaddr_un*)nullptr)->sun_path);
constexpr std::size_t kRpcLineCapacity = 128 * 1024;
constexpr std::uint64_t kRpcTransportTimeoutNs = 2000000000ull;
constexpr std::uint32_t kPendingEmpty = 0;
constexpr std::uint32_t kPendingWriting = 1;
constexpr std::uint32_t kPendingReady = 2;
constexpr std::uint32_t kPendingRunning = 3;
// Consecutive outer Events from one unpinned thread before the monitor moves
// its sample thread there. A story load can hand Event dispatch to a new
// thread, and the old thread then never fires again.
constexpr std::uint32_t kMonitorRebindSkips = 8;
// Live party/enemy frame: candidates come from the watched party list and from
// character GUIDs seen in recent Event arguments. Osiris has no enumeration
// query for characters, so the event stream is the discovery source.
constexpr std::size_t kPartyWatchCapacity = 8;
constexpr std::size_t kSeenCharacterCapacity = 64;
constexpr std::uint64_t kSeenCharacterTtlNs = 300ull * 1000000000ull;
// Osiris has no character enumeration query, and Event arguments have only ever
// carried party GUIDs, so nearby characters come from distance probes over a
// candidate list the save supplies (one probe per candidate, 8 per frame).
// The save supplies the whole world's CharacterFactory records (192 in the
// current campaign). Capping at 64 dropped 128 of them, including every
// character standing within the 30 m radius, so nothing was ever remembered as
// nearby.
constexpr std::size_t kNearbyCandidateCapacity = 256;
constexpr std::uint32_t kNearbyScanPerFrame = 8;
constexpr double kNearbyRadiusMeters = 30.0;
constexpr std::size_t kNearbyKeepCapacity = 8;
constexpr std::uint64_t kNearbyTtlNs = 60ull * 1000000000ull;
constexpr std::uint64_t kPartyFrameIntervalNs = 1000000000ull;
constexpr std::size_t kGuidTextCapacity = 64;
enum class PendingKind : std::uint8_t { IntegerSum, PlayerSample, ReadBatch, CharacterRead, InventoryView };
enum class PlayerSampleMode : std::uint8_t { Manual, Monitor, Stopped };
struct AtomicLastResult {
    std::atomic<std::uint64_t> version{0};
    std::atomic<std::uint8_t> present{0};
    std::atomic<std::uint8_t> request_id[kRequestIdCapacity];
    std::atomic<std::uint64_t> tid{0};
    std::atomic<std::uint64_t> epoch{0};
    std::atomic<std::int32_t> a{0};
    std::atomic<std::int32_t> b{0};
    std::atomic<std::uint32_t> status{0};
    std::atomic<std::uint32_t> mapping_count{0};
    std::atomic<std::uint32_t> function_id{0};
    std::atomic<std::int32_t> output{0};
    std::atomic<std::uint8_t> output_type{0};
    std::atomic<std::uint8_t> query_called{0};
    std::atomic<std::uint8_t> query_handled{0};
};


struct LogRecord {
    char kind[24];
    char function[24];
    char request_id[kRequestIdCapacity];
    std::uint64_t ns;
    std::uint64_t tid;
    std::uint64_t epoch;
    std::uint64_t dropped;
    std::uint32_t depth;
    std::uint32_t event_id;
    std::uint32_t active_lifecycles;
    std::uint32_t mapping_count;
    std::uint32_t function_id;
    std::int32_t a;
    std::int32_t b;
    std::int32_t output;
    std::uint8_t output_type;
    std::uint8_t query_called;
    std::uint8_t query_handled;
    std::uint8_t argument_count;
    std::uint8_t argument_types[kArgumentTypeLimit];
    std::uint8_t has_event_id;
    std::uint8_t has_argument_shape;
    std::uint8_t arguments_truncated;
    std::uint8_t has_request_id;
    std::uint8_t has_sum_result;
    dos2live::SumStatus sum_status;
    std::int64_t return_value;
    std::uint8_t has_return_info;
    std::uint8_t return_available;

};
struct PlayerLogRecord {
    char kind[24];
    char request_id[kRequestIdCapacity];
    bool has_request_id;
    std::uint64_t sequence;
    std::uint64_t epoch;
    std::uint64_t tid;
    std::uint64_t sampled_ns;
    dos2live::PlayerStateResult result;
};

struct PlayerLogRing {
    pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER;
    std::size_t read_position{0};
    std::size_t write_position{0};
    std::size_t count{0};
    PlayerLogRecord records[kPlayerLogCapacity];
};

struct PlayerSnapshot {
    bool present{false};
    std::uint64_t sequence{0};
    std::uint64_t epoch{0};
    std::uint64_t tid{0};
    std::uint64_t sampled_ns{0};
    PlayerSampleMode mode{PlayerSampleMode::Manual};
    dos2live::PlayerStateResult result{};
};

struct RingSlot {
    std::atomic<std::uint64_t> sequence{0};
    LogRecord record{};
};

struct LogRing {
    std::atomic<std::uint64_t> enqueue_position{0};
    std::atomic<std::uint64_t> dequeue_position{0};
    RingSlot slots[kRingCapacity];
};

struct PendingRequest {
    PendingKind kind{PendingKind::IntegerSum};
    char request_id[kRequestIdCapacity];
    std::int32_t a;
    std::int32_t b;
    std::uint64_t expected_tid;
    std::uint64_t expected_epoch;
    std::uint64_t deadline_ns{0};
};

struct LastResultSnapshot {
    bool present;
    char request_id[kRequestIdCapacity];
    std::uint64_t tid;
    std::uint64_t epoch;
    std::int32_t a;
    std::int32_t b;
    dos2live::SumResult result;
};

AtomicLastResult g_last_result;

LogRing g_log_ring;
PlayerLogRing g_player_log_ring;
PlayerSnapshot g_player_snapshot;
PendingRequest g_pending_request{};
dos2live::ReadRequest g_read_requests[dos2live::kReadMaxBatch]{};
dos2live::ReadResult g_read_results[dos2live::kReadMaxBatch]{};
dos2live::CharacterNativeSnapshotResult g_character_native{};
dos2live::CharacterInventorySnapshotResult g_inventory_native{};
std::uint32_t g_read_count{0};
bool g_read_complete{false};
std::uint64_t g_read_sampled_ns{0};
std::uint64_t g_read_tid{0};
std::uint64_t g_read_epoch{0};
pthread_cond_t g_read_condition = PTHREAD_COND_INITIALIZER;
pthread_mutex_t g_read_rpc_mutex = PTHREAD_MUTEX_INITIALIZER;
pthread_cond_t g_read_rpc_condition = PTHREAD_COND_INITIALIZER;
int g_read_rpc_client{-1};
NSDictionary* g_read_rpc_request = nil;
std::uint64_t g_read_rpc_accepted_ns{0};
std::atomic<std::uint64_t> g_epoch{0};
std::atomic<std::uint64_t> g_event_count{0};
std::atomic<std::uint64_t> g_last_event_tid{0};
std::atomic<std::uint64_t> g_last_event_ns{0};
std::atomic<std::uint64_t> g_main_thread_tid{0};
std::atomic<std::uint32_t> g_active_lifecycles{0};
pthread_mutex_t g_osiris_admission_mutex = PTHREAD_RECURSIVE_MUTEX_INITIALIZER;
std::atomic<std::uint32_t> g_pending_state{kPendingEmpty};
std::atomic<std::uint64_t> g_dropped_records{0};
std::atomic<std::uint64_t> g_dropped_player_records{0};
std::atomic<std::uint32_t> g_observer_calls{0};
std::atomic<bool> g_observation_enabled{false};
std::atomic<bool> g_logging_enabled{false};
std::atomic<bool> g_stopping{false};
std::atomic<bool> g_control_ready{false};
std::atomic<bool> g_log_ready{false};
std::atomic<bool> g_monitor_enabled{false};
std::atomic<bool> g_monitor_follow_reloads{false};
std::atomic<bool> g_monitor_priority_dirty{false};
std::atomic<bool> g_monitor_dirty{false};
std::atomic<std::uint64_t> g_monitor_tid{0};
std::atomic<std::uint64_t> g_monitor_candidate_tid{0};
std::atomic<std::uint32_t> g_monitor_candidate_skips{0};
std::atomic<std::uint64_t> g_monitor_epoch{0};
std::atomic<std::uint64_t> g_monitor_last_sample_ns{0};
std::atomic<std::uint32_t> g_monitor_interval_ms{250};
std::atomic<std::uint64_t> g_monitor_sample_count{0};
std::atomic<std::uint64_t> g_monitor_skipped_tid_count{0};
std::atomic<std::uint64_t> g_monitor_rate_limited_count{0};
std::atomic<std::uint64_t> g_monitor_pending_count{0};
std::atomic<std::uint64_t> g_monitor_priority_count{0};
std::atomic<std::uint64_t> g_monitor_reload_count{0};
std::atomic<std::uint64_t> g_monitor_rebind_count{0};
struct SeenCharacterEntry {
    char guid[kGuidTextCapacity]{};
    std::uint64_t last_ns{0};
};
SeenCharacterEntry g_seen_characters[kSeenCharacterCapacity]{};
std::uint32_t g_seen_character_count{0};
pthread_mutex_t g_seen_character_mutex = PTHREAD_MUTEX_INITIALIZER;
char g_party_watch_guids[kPartyWatchCapacity][kGuidTextCapacity]{};
std::uint32_t g_party_watch_count{0};
char g_party_candidates[kNearbyCandidateCapacity][kGuidTextCapacity]{};
std::uint32_t g_party_candidate_count{0};
std::uint32_t g_party_candidate_cursor{0};
std::uint64_t g_party_scan_count{0};
char g_nearby_guids[kNearbyKeepCapacity][kGuidTextCapacity]{};
std::uint64_t g_nearby_ns[kNearbyKeepCapacity]{};
std::uint32_t g_nearby_count{0};
dos2live::PartyFrameResult g_party_frame{};
std::atomic<std::uint64_t> g_party_frame_sequence{0};
std::atomic<std::uint64_t> g_party_frame_epoch{0};
std::atomic<std::uint64_t> g_party_frame_tid{0};
std::atomic<std::uint64_t> g_party_frame_sampled_ns{0};
std::uint64_t g_party_frame_next_ns{0};
char g_log_path[kLogPathCapacity]{};
char g_socket_path[kSocketPathCapacity]{};
thread_local std::uint32_t g_hook_depth = 0;
thread_local std::uint32_t g_event_depth = 0;


void copy_text(char* destination, std::size_t capacity, const char* source) {
    if (capacity == 0) return;
    std::size_t i = 0;
    if (source != nullptr) {
        while (i + 1 < capacity && source[i] != '\0') {
            destination[i] = source[i];
            ++i;
        }
    }
    destination[i] = '\0';
}

bool copy_env(char* destination, std::size_t capacity, const char* name) {
    const char* value = std::getenv(name);
    if (value == nullptr || value[0] == '\0') {
        if (capacity != 0) destination[0] = '\0';
        return false;
    }
    std::size_t length = std::strlen(value);
    if (length >= capacity) {
        if (capacity != 0) destination[0] = '\0';
        return false;
    }
    std::memcpy(destination, value, length + 1);
    return true;
}

std::uint64_t monotonic_ns() {
    timespec value{};
    if (clock_gettime(CLOCK_MONOTONIC, &value) != 0) return 0;
    return static_cast<std::uint64_t>(value.tv_sec) * 1000000000ull +
           static_cast<std::uint64_t>(value.tv_nsec);
}

std::uint64_t current_tid() {
    std::uint64_t tid = 0;
    (void)pthread_threadid_np(nullptr, &tid);
    return tid;
}

bool ring_push(const LogRecord& record) {
    std::uint64_t position = g_log_ring.enqueue_position.load(std::memory_order_relaxed);
    for (;;) {
        RingSlot& slot = g_log_ring.slots[position % kRingCapacity];
        const std::uint64_t sequence = slot.sequence.load(std::memory_order_acquire);
        if (sequence == position) {
            if (g_log_ring.enqueue_position.compare_exchange_weak(
                    position, position + 1, std::memory_order_relaxed)) {
                slot.record = record;
                slot.sequence.store(position + 1, std::memory_order_release);
                return true;
            }
        } else if (sequence < position) {
            return false;
        } else {
            position = g_log_ring.enqueue_position.load(std::memory_order_relaxed);
        }
    }
}

bool ring_pop(LogRecord& record) {
    std::uint64_t position = g_log_ring.dequeue_position.load(std::memory_order_relaxed);
    for (;;) {
        RingSlot& slot = g_log_ring.slots[position % kRingCapacity];
        const std::uint64_t sequence = slot.sequence.load(std::memory_order_acquire);
        if (sequence == position + 1) {
            if (g_log_ring.dequeue_position.compare_exchange_weak(
                    position, position + 1, std::memory_order_relaxed)) {
                record = slot.record;
                slot.sequence.store(position + kRingCapacity, std::memory_order_release);
                return true;
            }
        } else if (sequence < position + 1) {
            return false;
        } else {
            position = g_log_ring.dequeue_position.load(std::memory_order_relaxed);
        }
    }
}

void enqueue_record(LogRecord& record) {
    if (!g_logging_enabled.load(std::memory_order_acquire) ||
        !g_observation_enabled.load(std::memory_order_acquire)) return;
    record.dropped = g_dropped_records.load(std::memory_order_relaxed);
    if (!ring_push(record)) g_dropped_records.fetch_add(1, std::memory_order_relaxed);
}

bool player_log_push(const PlayerLogRecord& record) {
    pthread_mutex_lock(&g_player_log_ring.mutex);
    if (g_player_log_ring.count == kPlayerLogCapacity) {
        pthread_mutex_unlock(&g_player_log_ring.mutex);
        g_dropped_player_records.fetch_add(1, std::memory_order_relaxed);
        return false;
    }
    g_player_log_ring.records[g_player_log_ring.write_position] = record;
    g_player_log_ring.write_position =
        (g_player_log_ring.write_position + 1) % kPlayerLogCapacity;
    ++g_player_log_ring.count;
    pthread_mutex_unlock(&g_player_log_ring.mutex);
    return true;
}

bool player_log_pop(PlayerLogRecord& record) {
    pthread_mutex_lock(&g_player_log_ring.mutex);
    if (g_player_log_ring.count == 0) {
        pthread_mutex_unlock(&g_player_log_ring.mutex);
        return false;
    }
    record = g_player_log_ring.records[g_player_log_ring.read_position];
    g_player_log_ring.read_position =
        (g_player_log_ring.read_position + 1) % kPlayerLogCapacity;
    --g_player_log_ring.count;
    pthread_mutex_unlock(&g_player_log_ring.mutex);
    return true;
}

bool player_log_pending() {
    pthread_mutex_lock(&g_player_log_ring.mutex);
    const bool pending = g_player_log_ring.count != 0;
    pthread_mutex_unlock(&g_player_log_ring.mutex);
    return pending;
}

void enqueue_player_log(const char* kind, const PlayerSnapshot& snapshot,
                        const char* request_id = nullptr) {
    if (!g_logging_enabled.load(std::memory_order_acquire) ||
        !g_observation_enabled.load(std::memory_order_acquire)) return;
    PlayerLogRecord record{};
    copy_text(record.kind, sizeof(record.kind), kind);
    if (request_id != nullptr) {
        copy_text(record.request_id, sizeof(record.request_id), request_id);
        record.has_request_id = true;
    }
    record.sequence = snapshot.sequence;
    record.epoch = snapshot.epoch;
    record.tid = snapshot.tid;
    record.sampled_ns = snapshot.sampled_ns;
    record.result = snapshot.result;
    (void)player_log_push(record);
}

bool valid_character_guid(const char* text) noexcept
{
    if (text == nullptr) {
        return false;
    }
    std::size_t length = 0;
    while (length < kGuidTextCapacity && text[length] != '\0') {
        const char c = text[length];
        const bool allowed = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') ||
            (c >= 'A' && c <= 'F') || c == '-';
        if (!allowed) {
            return false;
        }
        ++length;
    }
    return length >= 8 && length < kGuidTextCapacity;
}

// Osiris has no query that lists characters, so any CHARACTERGUID argument of
// an Event makes that character a candidate for the live party frame.
void remember_seen_character(const char* guid) noexcept
{
    if (!valid_character_guid(guid)) {
        return;
    }
    const std::uint64_t now = monotonic_ns();
    pthread_mutex_lock(&g_seen_character_mutex);
    std::uint32_t slot = kSeenCharacterCapacity;
    for (std::uint32_t i = 0; i < g_seen_character_count; ++i) {
        if (std::strcmp(g_seen_characters[i].guid, guid) == 0) {
            slot = i;
            break;
        }
    }
    if (slot == kSeenCharacterCapacity) {
        if (g_seen_character_count < kSeenCharacterCapacity) {
            slot = g_seen_character_count++;
        } else {
            slot = 0;
            for (std::uint32_t i = 1; i < g_seen_character_count; ++i) {
                if (g_seen_characters[i].last_ns < g_seen_characters[slot].last_ns) {
                    slot = i;
                }
            }
        }
    }
    copy_text(g_seen_characters[slot].guid, sizeof(g_seen_characters[slot].guid), guid);
    g_seen_characters[slot].last_ns = now;
    pthread_mutex_unlock(&g_seen_character_mutex);
}

void record_event_characters(void* args) noexcept
{
    auto* argument = static_cast<unsigned char*>(args);
    std::uint32_t depth = 0;
    while (argument != nullptr && depth < kArgumentTypeLimit) {
        if (argument[0] == 6) { // CHARACTERGUID
            const char* guid = nullptr;
            std::memcpy(&guid, argument + 8, sizeof(guid));
            remember_seen_character(guid);
        }
        void* next = nullptr;
        std::memcpy(&next, argument + 16, sizeof(next));
        argument = static_cast<unsigned char*>(next);
        ++depth;
    }
}

// The caller holds the admission lock, so the watch list and the frame are
// stable. Candidates are the host, then watched party members, then recently
// seen characters; read_party_frame sorts the result.
void remember_nearby(const char* guid, std::uint64_t now) noexcept
{
    for (std::uint32_t i = 0; i < g_nearby_count; ++i) {
        if (std::strcmp(g_nearby_guids[i], guid) == 0) {
            g_nearby_ns[i] = now;
            return;
        }
    }
    std::uint32_t slot = g_nearby_count;
    if (slot >= kNearbyKeepCapacity) {
        slot = 0;
        for (std::uint32_t i = 1; i < g_nearby_count; ++i) {
            if (g_nearby_ns[i] < g_nearby_ns[slot]) slot = i;
        }
    } else {
        ++g_nearby_count;
    }
    copy_text(g_nearby_guids[slot], kGuidTextCapacity, guid);
    g_nearby_ns[slot] = now;
}

// Probes a rolling slice of the save-provided candidates with one
// GetDistanceTo each; characters inside the radius are kept for a minute.
void scan_nearby_candidates(std::uint64_t epoch, const char* host) noexcept
{
    if (g_party_candidate_count == 0 || host == nullptr || host[0] == '\0') {
        return;
    }
    const dos2live::ReadQuerySpec* spec = dos2live::find_read_query("GetDistanceTo");
    if (spec == nullptr) {
        return;
    }
    const std::uint32_t scan = g_party_candidate_count < kNearbyScanPerFrame
        ? static_cast<std::uint32_t>(g_party_candidate_count) : kNearbyScanPerFrame;
    dos2live::ReadRequest requests[kNearbyScanPerFrame]{};
    dos2live::ReadResult results[kNearbyScanPerFrame]{};
    char copies[kNearbyScanPerFrame][kGuidTextCapacity]{};
    for (std::uint32_t i = 0; i < scan; ++i) {
        const std::uint32_t index =
            (g_party_candidate_cursor + i) % static_cast<std::uint32_t>(g_party_candidate_count);
        copy_text(copies[i], sizeof(copies[i]), g_party_candidates[index]);
        requests[i].query_index = spec->index;
        copy_text(requests[i].inputs[0].text, sizeof(requests[i].inputs[0].text), host);
        copy_text(requests[i].inputs[1].text, sizeof(requests[i].inputs[1].text), copies[i]);
    }
    g_party_candidate_cursor =
        (g_party_candidate_cursor + scan) % static_cast<std::uint32_t>(g_party_candidate_count);
    g_party_scan_count += scan;
    dos2live::execute_read_batch(epoch, requests, scan, results);
    const std::uint64_t now = monotonic_ns();
    for (std::uint32_t i = 0; i < scan; ++i) {
        if (results[i].status != dos2live::ReadStatus::Ok || !results[i].valid) {
            continue;
        }
        if (!(results[i].real <= kNearbyRadiusMeters)) {
            continue;
        }
        remember_nearby(copies[i], now);
    }
}

void sample_party_frame(std::uint64_t epoch, std::uint64_t tid, const char* host) noexcept
{
    if (host == nullptr || host[0] == '\0') {
        return;
    }
    const char* candidates[dos2live::kPartyFrameLimit]{};
    char copies[dos2live::kPartyFrameLimit][kGuidTextCapacity]{};
    std::uint32_t count = 0;
    const auto add_candidate = [&](const char* guid) {
        if (count >= dos2live::kPartyFrameLimit || !valid_character_guid(guid)) {
            return;
        }
        for (std::uint32_t i = 0; i < count; ++i) {
            if (std::strcmp(candidates[i], guid) == 0) {
                return;
            }
        }
        copy_text(copies[count], sizeof(copies[count]), guid);
        candidates[count] = copies[count];
        ++count;
    };
    add_candidate(host);
    for (std::uint32_t i = 0; i < g_party_watch_count; ++i) {
        add_candidate(g_party_watch_guids[i]);
    }
    scan_nearby_candidates(epoch, host);
    const std::uint64_t now = monotonic_ns();
    for (std::uint32_t i = 0; i < g_nearby_count; ++i) {
        if (now - g_nearby_ns[i] > kNearbyTtlNs) {
            continue;
        }
        add_candidate(g_nearby_guids[i]);
    }
    pthread_mutex_lock(&g_seen_character_mutex);
    for (std::uint32_t i = 0; i < g_seen_character_count && count < dos2live::kPartyFrameLimit; ++i) {
        if (now - g_seen_characters[i].last_ns > kSeenCharacterTtlNs) {
            continue;
        }
        add_candidate(g_seen_characters[i].guid);
    }
    pthread_mutex_unlock(&g_seen_character_mutex);

    dos2live::PartyFrameResult frame{};
    dos2live::read_party_frame(epoch, candidates, count, frame);
    if (frame.count == 0) {
        // A pass whose reads all failed (a lifecycle in progress, a stale epoch)
        // must not blank the page; keep the previous frame until one succeeds.
        return;
    }
    g_party_frame = frame;
    g_party_frame_sequence.fetch_add(1, std::memory_order_release);
    g_party_frame_epoch.store(epoch, std::memory_order_release);
    g_party_frame_tid.store(tid, std::memory_order_release);
    g_party_frame_sampled_ns.store(monotonic_ns(), std::memory_order_release);
}

// Callers hold g_osiris_admission_mutex so status sees one epoch and snapshot.
void publish_player_snapshot(std::uint64_t tid, std::uint64_t epoch,
                             std::uint64_t sampled_ns, PlayerSampleMode mode,
                             const dos2live::PlayerStateResult& result,
                             const char* request_id) {
    PlayerSnapshot snapshot{};
    snapshot.present = true;
    snapshot.sequence = g_player_snapshot.sequence + 1;
    snapshot.epoch = epoch;
    snapshot.tid = tid;
    snapshot.sampled_ns = sampled_ns;
    snapshot.mode = mode;
    snapshot.result = result;
    g_player_snapshot = snapshot;

    enqueue_player_log("player_state", snapshot);
    if (request_id != nullptr) {
        enqueue_player_log("player_sample_result", snapshot, request_id);
    }
}

void capture_argument_shape(void* first, LogRecord& record) {
    record.has_argument_shape = 1;
    auto* argument = static_cast<unsigned char*>(first);
    while (argument != nullptr && record.argument_count < kArgumentTypeLimit) {
        record.argument_types[record.argument_count++] = argument[0];
        void* next = nullptr;
        // COsiArgumentDesc is 24 bytes in the installed library; NextParam is
        // at byte 16.  Only this synchronous shape walk reads the native chain.
        std::memcpy(&next, argument + 16, sizeof(next));
        argument = static_cast<unsigned char*>(next);
    }
    record.arguments_truncated = argument != nullptr ? 1 : 0;
}

void append_format(char* output, std::size_t capacity, std::size_t& used,
                   const char* format, ...) {
    if (used >= capacity) return;
    va_list arguments;
    va_start(arguments, format);
    int written = std::vsnprintf(output + used, capacity - used, format, arguments);
    va_end(arguments);
    if (written < 0) return;
    const std::size_t remaining = capacity - used;
    used += static_cast<std::size_t>(written) >= remaining
        ? remaining - 1
        : static_cast<std::size_t>(written);
}

void append_json_string(char* output, std::size_t capacity, std::size_t& used,
                        const char* value) {
    append_format(output, capacity, used, "\"");
    for (const unsigned char* p = reinterpret_cast<const unsigned char*>(value);
         p != nullptr && *p != 0 && used + 7 < capacity; ++p) {
        switch (*p) {
            case '"': append_format(output, capacity, used, "\\\""); break;
            case '\\': append_format(output, capacity, used, "\\\\"); break;
            case '\b': append_format(output, capacity, used, "\\b"); break;
            case '\f': append_format(output, capacity, used, "\\f"); break;
            case '\n': append_format(output, capacity, used, "\\n"); break;
            case '\r': append_format(output, capacity, used, "\\r"); break;
            case '\t': append_format(output, capacity, used, "\\t"); break;
            default:
                if (*p < 0x20) append_format(output, capacity, used, "\\u%04x", *p);
                else append_format(output, capacity, used, "%c", *p);
                break;
        }
    }
    append_format(output, capacity, used, "\"");
}

void append_json_string_n(char* output, std::size_t capacity, std::size_t& used,
                          const char* value, std::size_t length) {
    append_format(output, capacity, used, "\"");
    for (std::size_t i = 0; value != nullptr && i < length && used + 7 < capacity; ++i) {
        const unsigned char byte = static_cast<unsigned char>(value[i]);
        switch (byte) {
            case '"': append_format(output, capacity, used, "\\\""); break;
            case '\\': append_format(output, capacity, used, "\\\\"); break;
            case '\b': append_format(output, capacity, used, "\\b"); break;
            case '\f': append_format(output, capacity, used, "\\f"); break;
            case '\n': append_format(output, capacity, used, "\\n"); break;
            case '\r': append_format(output, capacity, used, "\\r"); break;
            case '\t': append_format(output, capacity, used, "\\t"); break;
            default:
                if (byte < 0x20) append_format(output, capacity, used, "\\u%04x", byte);
                else append_format(output, capacity, used, "%c", byte);
                break;
        }
    }
    append_format(output, capacity, used, "\"");
}

const char* record_kind_name(const LogRecord& record) {
    return record.kind[0] != '\0' ? record.kind : "unknown";
}

bool write_all(int fd, const char* bytes, std::size_t length) {
    std::size_t written = 0;
    while (written < length) {
        ssize_t amount = ::write(fd, bytes + written, length - written);
        if (amount < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (amount == 0) return false;
        written += static_cast<std::size_t>(amount);
    }
    return true;
}

std::size_t format_record_json(char* line, std::size_t capacity,
                               const LogRecord& record) {
    std::size_t used = 0;
    append_format(line, capacity, used, "{\"kind\":");
    append_json_string(line, capacity, used, record_kind_name(record));
    append_format(line, capacity, used,
        ",\"ns\":%llu,\"tid\":\"%llu\",\"depth\":%u,\"epoch\":\"%llu\","
        "\"active_lifecycles\":%u,\"dropped\":%llu",
        static_cast<unsigned long long>(record.ns),
        static_cast<unsigned long long>(record.tid), record.depth,
        static_cast<unsigned long long>(record.epoch), record.active_lifecycles,
        static_cast<unsigned long long>(record.dropped));
    if (record.function[0] != '\0') {
        append_format(line, capacity, used, ",\"function\":");
        append_json_string(line, capacity, used, record.function);
    }
    if (record.has_event_id) {
        append_format(line, capacity, used, ",\"event_id\":%u", record.event_id);
    }
    if (record.has_argument_shape) {
        append_format(line, capacity, used, ",\"argument_types\":[");
        for (std::uint8_t i = 0; i < record.argument_count; ++i) {
            append_format(line, capacity, used, "%s%u", i == 0 ? "" : ",",
                          static_cast<unsigned>(record.argument_types[i]));
        }
        append_format(line, capacity, used, "],\"arguments_truncated\":%s",
                      record.arguments_truncated ? "true" : "false");
    }
    if (record.has_request_id) {
        append_format(line, capacity, used, ",\"request_id\":");
        append_json_string(line, capacity, used, record.request_id);
    }
    if (record.has_sum_result) {
        append_format(line, capacity, used,
            ",\"a\":%d,\"b\":%d,\"sum_status\":", record.a, record.b);
        append_json_string(line, capacity, used,
                           dos2live::sum_status_name(record.sum_status));
        append_format(line, capacity, used,
            ",\"mapping_count\":%u,\"function_id\":%u,\"output\":%d,"
            "\"output_type\":%u,\"query_called\":%s,\"query_handled\":%s",
            record.mapping_count, record.function_id, record.output,
            static_cast<unsigned>(record.output_type),
            record.query_called ? "true" : "false",
            record.query_handled ? "true" : "false");
    }
    if (record.has_return_info) {
        append_format(line, capacity, used, ",\"return_value\":");
        if (record.return_available) {
            append_format(line, capacity, used, "%lld",
                          static_cast<long long>(record.return_value));
        } else {
            append_format(line, capacity, used, "null");
        }
        append_format(line, capacity, used, ",\"return_available\":%s",
                      record.return_available ? "true" : "false");
    }
    append_format(line, capacity, used, "}\n");
    return used;
}

void append_percent_json(char* output, std::size_t capacity, std::size_t& used,
                         const char* name, const dos2live::PercentValue& value) {
    append_format(output, capacity, used, ",\"%s_pct\":", name);
    if (value.valid && std::isfinite(value.value)) {
        append_format(output, capacity, used, "%.9g", static_cast<double>(value.value));
    } else {
        append_format(output, capacity, used, "null");
    }
}

void append_native_percent_json(char* output, std::size_t capacity, std::size_t& used,
                                const char* name, const dos2live::PercentValue& value) {
    append_format(output, capacity, used,
        ",\"%s\":{\"handled\":%s,\"type\":%u,\"valid\":%s}",
        name, value.query_handled ? "true" : "false",
        static_cast<unsigned>(value.output_type),
        value.valid && std::isfinite(value.value) ? "true" : "false");
}

std::size_t format_player_log_json(char* output, std::size_t capacity,
                                  const PlayerLogRecord& record) {
    const dos2live::PlayerStateResult& result = record.result;
    const bool host_valid = result.host_query_handled && result.guid_length != 0 &&
        result.guid_length < dos2live::kPlayerGuidCapacity && result.guid[0] != '\0';
    std::size_t used = 0;
    append_format(output, capacity, used, "{\"kind\":");
    append_json_string(output, capacity, used, record.kind);
    append_format(output, capacity, used,
        ",\"sequence\":\"%llu\",\"epoch\":\"%llu\",\"tid\":\"%llu\","
        "\"sampled_ns\":\"%llu\",\"status\":",
        static_cast<unsigned long long>(record.sequence),
        static_cast<unsigned long long>(record.epoch),
        static_cast<unsigned long long>(record.tid),
        static_cast<unsigned long long>(record.sampled_ns));
    append_json_string(output, capacity, used, dos2live::player_status_name(result.status));
    append_format(output, capacity, used, ",\"guid\":");
    if (host_valid) append_json_string_n(output, capacity, used, result.guid, result.guid_length);
    else append_format(output, capacity, used, "null");
    append_format(output, capacity, used, ",\"guid_output_type\":%u",
                  static_cast<unsigned>(result.guid_output_type));
    append_percent_json(output, capacity, used, "vitality", result.vitality);
    append_percent_json(output, capacity, used, "armor", result.armor);
    append_percent_json(output, capacity, used, "magic_armor", result.magic_armor);
    append_format(output, capacity, used,
        ",\"native_result\":{\"host\":{\"handled\":%s,\"type\":%u,\"valid\":%s}",
        result.host_query_handled ? "true" : "false",
        static_cast<unsigned>(result.guid_output_type), host_valid ? "true" : "false");
    append_native_percent_json(output, capacity, used, "vitality", result.vitality);
    append_native_percent_json(output, capacity, used, "armor", result.armor);
    append_native_percent_json(output, capacity, used, "magic_armor", result.magic_armor);
    append_format(output, capacity, used,
        ",\"mapping_count\":%u,\"function_ids\":[%u,%u,%u,%u],\"queries_called\":%u}",
        result.mapping_count, result.function_ids[0], result.function_ids[1],
        result.function_ids[2], result.function_ids[3], result.queries_called);
    if (record.has_request_id) {
        append_format(output, capacity, used, ",\"request_id\":");
        append_json_string(output, capacity, used, record.request_id);
    }
    append_format(output, capacity, used, "}\n");
    return used;
}

LogRecord make_record(const char* kind, const char* function, std::uint64_t tid,
                      std::uint64_t epoch, std::uint32_t depth) {
    LogRecord record{};
    copy_text(record.kind, sizeof(record.kind), kind);
    copy_text(record.function, sizeof(record.function), function);
    record.ns = monotonic_ns();
    record.tid = tid;
    record.epoch = epoch;
    record.depth = depth;
    record.active_lifecycles = g_active_lifecycles.load(std::memory_order_relaxed);
    return record;
}

class ObserverLease {
public:
    ObserverLease() {
        if (!g_observation_enabled.load(std::memory_order_acquire)) return;
        g_observer_calls.fetch_add(1, std::memory_order_acq_rel);
        if (!g_observation_enabled.load(std::memory_order_acquire)) {
            g_observer_calls.fetch_sub(1, std::memory_order_release);
            return;
        }
        active_ = true;
    }
    ~ObserverLease() {
        if (active_) g_observer_calls.fetch_sub(1, std::memory_order_release);
    }
    bool active() const { return active_; }
private:
    bool active_{false};
};
void run_pending_after_outer_event(std::uint64_t tid, std::uint32_t event_id);
class EventScope {
public:
    EventScope(std::uint32_t event_id, void* args, std::uint64_t tid)
        : event_id_(event_id), tid_(tid), depth_(++g_hook_depth),
          event_depth_(++g_event_depth), active_(true) {
        const std::uint64_t epoch = g_epoch.load(std::memory_order_acquire);
        const std::uint64_t ns = monotonic_ns();
        g_event_count.fetch_add(1, std::memory_order_relaxed);
        g_last_event_tid.store(tid_, std::memory_order_release);
        g_last_event_ns.store(ns, std::memory_order_release);
        record_event_characters(args);
        LogRecord record = make_record("event_enter", "Event", tid_, epoch, depth_);
        record.ns = ns;
        record.event_id = event_id_;
        record.has_event_id = 1;
        capture_argument_shape(args, record);
        enqueue_record(record);
    }

    ~EventScope() {
        if (active_) finish(false, false, 0);
    }

    void finish(bool may_run_query, bool return_available, std::int32_t return_value) {
        if (!active_) return;
        const std::uint64_t epoch = g_epoch.load(std::memory_order_acquire);
        LogRecord record = make_record("event_exit", "Event", tid_, epoch, depth_);
        record.event_id = event_id_;
        record.has_event_id = 1;
        record.has_return_info = 1;
        record.return_available = return_available ? 1 : 0;
        if (return_available) record.return_value = return_value;
        enqueue_record(record);
        --g_event_depth;
        --g_hook_depth;
        active_ = false;
        if (may_run_query && event_depth_ == 1 &&
            g_observation_enabled.load(std::memory_order_acquire)) {
            run_pending_after_outer_event(tid_, event_id_);
        }
    }

private:
    std::uint32_t event_id_;
    std::uint64_t tid_;
    std::uint32_t depth_;
    std::uint32_t event_depth_;
    bool active_;
};

void store_last_result(const PendingRequest& request, std::uint64_t tid,
                       std::uint64_t epoch, const dos2live::SumResult& result) {
    g_last_result.version.fetch_add(1, std::memory_order_seq_cst);
    for (std::size_t i = 0; i < kRequestIdCapacity; ++i) {
        g_last_result.request_id[i].store(
            static_cast<std::uint8_t>(request.request_id[i]), std::memory_order_seq_cst);
    }
    g_last_result.tid.store(tid, std::memory_order_seq_cst);
    g_last_result.epoch.store(epoch, std::memory_order_seq_cst);
    g_last_result.a.store(request.a, std::memory_order_seq_cst);
    g_last_result.b.store(request.b, std::memory_order_seq_cst);
    g_last_result.status.store(static_cast<std::uint32_t>(result.status), std::memory_order_seq_cst);
    g_last_result.mapping_count.store(result.mapping_count, std::memory_order_seq_cst);
    g_last_result.function_id.store(result.function_id, std::memory_order_seq_cst);
    g_last_result.output.store(result.output, std::memory_order_seq_cst);
    g_last_result.output_type.store(result.output_type, std::memory_order_seq_cst);
    g_last_result.query_called.store(result.query_called ? 1 : 0, std::memory_order_seq_cst);
    g_last_result.query_handled.store(result.query_handled ? 1 : 0, std::memory_order_seq_cst);
    g_last_result.present.store(1, std::memory_order_seq_cst);
    g_last_result.version.fetch_add(1, std::memory_order_seq_cst);
}

LastResultSnapshot load_last_result() {
    LastResultSnapshot snapshot{};
    for (;;) {
        const std::uint64_t before = g_last_result.version.load(std::memory_order_seq_cst);
        if (before & 1u) continue;
        snapshot.present = g_last_result.present.load(std::memory_order_seq_cst) != 0;
        for (std::size_t i = 0; i < kRequestIdCapacity; ++i) {
            snapshot.request_id[i] = static_cast<char>(
                g_last_result.request_id[i].load(std::memory_order_seq_cst));
        }
        snapshot.tid = g_last_result.tid.load(std::memory_order_seq_cst);
        snapshot.epoch = g_last_result.epoch.load(std::memory_order_seq_cst);
        snapshot.a = g_last_result.a.load(std::memory_order_seq_cst);
        snapshot.b = g_last_result.b.load(std::memory_order_seq_cst);
        snapshot.result.status = static_cast<dos2live::SumStatus>(
            g_last_result.status.load(std::memory_order_seq_cst));
        snapshot.result.mapping_count = g_last_result.mapping_count.load(std::memory_order_seq_cst);
        snapshot.result.function_id = g_last_result.function_id.load(std::memory_order_seq_cst);
        snapshot.result.output = g_last_result.output.load(std::memory_order_seq_cst);
        snapshot.result.output_type = g_last_result.output_type.load(std::memory_order_seq_cst);
        snapshot.result.query_called = g_last_result.query_called.load(std::memory_order_seq_cst) != 0;
        snapshot.result.query_handled = g_last_result.query_handled.load(std::memory_order_seq_cst) != 0;
        const std::uint64_t after = g_last_result.version.load(std::memory_order_seq_cst);
        if (before == after) return snapshot;
    }
}

// The caller holds the admission lock. Clear the queue before waking the RPC
// worker so the next request cannot observe a completed request as still busy.
void complete_read_request(std::uint64_t tid, std::uint64_t epoch) {
    g_read_sampled_ns = monotonic_ns();
    g_read_tid = tid;
    g_read_epoch = epoch;
    g_read_complete = true;
    g_pending_state.store(kPendingEmpty, std::memory_order_release);
    pthread_cond_signal(&g_read_condition);
}

void run_pending_after_outer_event(std::uint64_t tid, std::uint32_t event_id) {
    const bool monitor_at_entry = g_monitor_enabled.load(std::memory_order_acquire);
    const std::uint64_t selected_tid = g_monitor_tid.load(std::memory_order_acquire);
    if (monitor_at_entry && tid != selected_tid) {
        g_monitor_dirty.store(true, std::memory_order_release);
    }
    if (g_stopping.load(std::memory_order_acquire) ||
        !g_observation_enabled.load(std::memory_order_acquire) ||
        !g_control_ready.load(std::memory_order_acquire) ||
        !g_log_ready.load(std::memory_order_acquire)) return;
    if (pthread_mutex_trylock(&g_osiris_admission_mutex) != 0) {
        if (g_monitor_enabled.load(std::memory_order_acquire)) {
            g_monitor_dirty.store(true, std::memory_order_release);
        }
        return;
    }
    if (g_active_lifecycles.load(std::memory_order_acquire) != 0) {
        if (g_monitor_enabled.load(std::memory_order_acquire)) {
            g_monitor_dirty.store(true, std::memory_order_release);
        }
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return;
    }
    const std::uint64_t current_epoch = g_epoch.load(std::memory_order_acquire);
    const bool monitoring = g_monitor_enabled.load(std::memory_order_acquire);
    const bool known_priority = monitoring &&
        dos2live::is_priority_player_event(current_epoch, event_id);
    if (known_priority) {
        g_monitor_priority_dirty.store(true, std::memory_order_release);
    }

    std::uint32_t state = g_pending_state.load(std::memory_order_acquire);
    if (state == kPendingReady) {
        std::uint32_t ready = kPendingReady;
        if (!g_pending_state.compare_exchange_strong(ready, kPendingRunning,
                std::memory_order_acq_rel, std::memory_order_acquire)) {
            pthread_mutex_unlock(&g_osiris_admission_mutex);
            return;
        }
        const PendingRequest request = g_pending_request;
        const std::uint64_t epoch = g_epoch.load(std::memory_order_acquire);
        if (epoch != request.expected_epoch ||
            (request.deadline_ns != 0 && monotonic_ns() >= request.deadline_ns) ||
            g_stopping.load(std::memory_order_acquire) ||
            !g_observation_enabled.load(std::memory_order_acquire) ||
            !g_control_ready.load(std::memory_order_acquire) ||
            !g_log_ready.load(std::memory_order_acquire)) {
            g_pending_state.store(kPendingEmpty, std::memory_order_release);
            pthread_mutex_unlock(&g_osiris_admission_mutex);
            return;
        }
        if (tid == 0 || tid != request.expected_tid) {
            if (g_monitor_enabled.load(std::memory_order_acquire) &&
                tid == g_monitor_tid.load(std::memory_order_acquire)) {
                g_monitor_dirty.store(true, std::memory_order_release);
            }
            g_pending_state.store(kPendingReady, std::memory_order_release);
            pthread_mutex_unlock(&g_osiris_admission_mutex);
            return;
        }

        if (request.kind == PendingKind::IntegerSum) {
            dos2live::SumResult result{};
            dos2live::execute_integer_sum(request.a, request.b, result);
            if (g_epoch.load(std::memory_order_acquire) != epoch) {
                result.status = dos2live::SumStatus::LifecycleChanged;
            }
            if (g_monitor_enabled.load(std::memory_order_acquire) &&
                tid == g_monitor_tid.load(std::memory_order_acquire)) {
                g_monitor_dirty.store(true, std::memory_order_release);
            }
            pthread_mutex_unlock(&g_osiris_admission_mutex);

            store_last_result(request, tid, epoch, result);
            LogRecord record = make_record("integer_sum_result", "IntegerSum", tid,
                                           epoch, g_hook_depth);
            record.has_request_id = 1;
            copy_text(record.request_id, sizeof(record.request_id), request.request_id);
            record.has_sum_result = 1;
            record.a = request.a;
            record.b = request.b;
            record.sum_status = result.status;
            record.mapping_count = result.mapping_count;
            record.function_id = result.function_id;
            record.output = result.output;
            record.output_type = result.output_type;
            record.query_called = result.query_called ? 1 : 0;
            record.query_handled = result.query_handled ? 1 : 0;
            enqueue_record(record);
        } else if (request.kind == PendingKind::CharacterRead) {
            dos2live::read_character_skills(epoch, g_read_requests[0].inputs[0].text, g_character_native);
            if (g_epoch.load(std::memory_order_acquire) != epoch) {
                g_character_native.status = dos2live::CharacterNativeSnapshotStatus::LifecycleChanged;
            }
            complete_read_request(tid, epoch);
            pthread_mutex_unlock(&g_osiris_admission_mutex);
            return;
        } else if (request.kind == PendingKind::InventoryView) {
            dos2live::read_inventory_contents(epoch, g_read_requests[0].inputs[0].text, g_inventory_native);
            if (g_epoch.load(std::memory_order_acquire) != epoch) {
                g_inventory_native.status = dos2live::NativeInventorySnapshotStatus::LifecycleChanged;
                g_inventory_native.complete = false;
            }
            complete_read_request(tid, epoch);
            pthread_mutex_unlock(&g_osiris_admission_mutex);
            return;
        } else if (request.kind == PendingKind::ReadBatch) {
            dos2live::execute_read_batch(epoch, g_read_requests, g_read_count, g_read_results);
            if (g_epoch.load(std::memory_order_acquire) != epoch) {
                for (std::uint32_t i = 0; i < g_read_count; ++i) {
                    g_read_results[i].status = dos2live::ReadStatus::LifecycleChanged;
                    g_read_results[i].valid = false;
                }
            }
            complete_read_request(tid, epoch);
            pthread_mutex_unlock(&g_osiris_admission_mutex);
            return;
        } else {
            dos2live::PlayerStateResult result{};
            const bool refresh_monitor =
                g_monitor_enabled.load(std::memory_order_acquire) &&
                tid == g_monitor_tid.load(std::memory_order_acquire);
            if (refresh_monitor) {
                g_monitor_dirty.exchange(false, std::memory_order_acq_rel);
                g_monitor_priority_dirty.exchange(false, std::memory_order_acq_rel);
            }
            dos2live::read_host_player_state(epoch, result);
            if (g_epoch.load(std::memory_order_acquire) != epoch) {
                result.status = dos2live::PlayerStatus::LifecycleChanged;
            }
            const std::uint64_t sampled_ns = monotonic_ns();
            if (refresh_monitor) {
                g_monitor_epoch.store(epoch, std::memory_order_release);
                g_monitor_last_sample_ns.store(sampled_ns, std::memory_order_release);
            }
            publish_player_snapshot(tid, epoch, sampled_ns, PlayerSampleMode::Manual,
                                    result, request.request_id);
            pthread_mutex_unlock(&g_osiris_admission_mutex);
        }
        std::uint32_t running = kPendingRunning;
        (void)g_pending_state.compare_exchange_strong(running, kPendingEmpty,
            std::memory_order_acq_rel, std::memory_order_acquire);
        return;
    }

    if (state != kPendingEmpty) {
        if (g_monitor_enabled.load(std::memory_order_acquire)) {
            g_monitor_pending_count.fetch_add(1, std::memory_order_relaxed);
            if (tid == g_monitor_tid.load(std::memory_order_acquire)) {
                g_monitor_dirty.store(true, std::memory_order_release);
            }
        }
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return;
    }
    if (!g_monitor_enabled.load(std::memory_order_acquire)) {
        g_monitor_dirty.store(false, std::memory_order_release);
        g_monitor_priority_dirty.store(false, std::memory_order_release);
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return;
    }

    const std::uint64_t epoch = g_epoch.load(std::memory_order_acquire);
    const bool epoch_changed = g_monitor_epoch.load(std::memory_order_acquire) != epoch;
    const std::uint64_t monitor_tid = g_monitor_tid.load(std::memory_order_acquire);
    if (tid == 0) {
        g_monitor_skipped_tid_count.fetch_add(1, std::memory_order_relaxed);
        g_monitor_dirty.store(true, std::memory_order_release);
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return;
    }
    if (tid != monitor_tid) {
        // A story load can move the outermost Event calls to another thread; the
        // pinned thread then never fires again and the monitor would report the
        // last pre-load sample forever. Move to the thread that carries the
        // current story: at once when the epoch advanced, otherwise after it has
        // clearly become the active event thread.
        std::uint32_t skips = 0;
        if (g_monitor_candidate_tid.load(std::memory_order_acquire) == tid) {
            skips = g_monitor_candidate_skips.fetch_add(1, std::memory_order_acq_rel) + 1;
        } else {
            g_monitor_candidate_tid.store(tid, std::memory_order_release);
            g_monitor_candidate_skips.store(1, std::memory_order_release);
            skips = 1;
        }
        if (!epoch_changed && skips < kMonitorRebindSkips) {
            g_monitor_skipped_tid_count.fetch_add(1, std::memory_order_relaxed);
            g_monitor_dirty.store(true, std::memory_order_release);
            pthread_mutex_unlock(&g_osiris_admission_mutex);
            return;
        }
        g_monitor_tid.store(tid, std::memory_order_release);
        g_monitor_candidate_tid.store(0, std::memory_order_release);
        g_monitor_candidate_skips.store(0, std::memory_order_release);
        g_monitor_rebind_count.fetch_add(1, std::memory_order_relaxed);
        g_monitor_dirty.store(true, std::memory_order_release);
    } else {
        g_monitor_candidate_tid.store(0, std::memory_order_release);
        g_monitor_candidate_skips.store(0, std::memory_order_release);
    }
    const bool deferred_priority =
        g_monitor_priority_dirty.exchange(false, std::memory_order_acq_rel);
    const bool priority = known_priority || deferred_priority;
    const bool dirty = g_monitor_dirty.load(std::memory_order_acquire);
    const std::uint64_t now = monotonic_ns();
    const std::uint64_t last_ns = g_monitor_last_sample_ns.load(std::memory_order_acquire);
    const std::uint64_t interval_ns =
        static_cast<std::uint64_t>(g_monitor_interval_ms.load(std::memory_order_acquire)) * 1000000ull;
    if (!epoch_changed && !priority && !dirty && last_ns != 0 &&
        (now < last_ns || now - last_ns < interval_ns)) {
        g_monitor_rate_limited_count.fetch_add(1, std::memory_order_relaxed);
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return;
    }
    std::uint32_t empty = kPendingEmpty;
    if (!g_pending_state.compare_exchange_strong(empty, kPendingRunning,
            std::memory_order_acq_rel, std::memory_order_acquire)) {
        g_monitor_pending_count.fetch_add(1, std::memory_order_relaxed);
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return;
    }

    g_monitor_dirty.exchange(false, std::memory_order_acq_rel);
    dos2live::PlayerStateResult result{};
    dos2live::read_host_player_state(epoch, result);
    if (g_epoch.load(std::memory_order_acquire) != epoch) {
        result.status = dos2live::PlayerStatus::LifecycleChanged;
    }
    const std::uint64_t sampled_ns = monotonic_ns();
    g_monitor_epoch.store(epoch, std::memory_order_release);
    g_monitor_last_sample_ns.store(sampled_ns, std::memory_order_release);
    g_monitor_sample_count.fetch_add(1, std::memory_order_relaxed);
    if (priority) g_monitor_priority_count.fetch_add(1, std::memory_order_relaxed);
    if (epoch_changed) g_monitor_reload_count.fetch_add(1, std::memory_order_relaxed);
    publish_player_snapshot(tid, epoch, sampled_ns, PlayerSampleMode::Monitor,
                            result, nullptr);
    const std::uint64_t frame_now = monotonic_ns();
    if (frame_now >= g_party_frame_next_ns || epoch_changed) {
        g_party_frame_next_ns = frame_now + kPartyFrameIntervalNs;
        if (result.host_query_handled && result.guid_length != 0 &&
            g_epoch.load(std::memory_order_acquire) == epoch) {
            sample_party_frame(epoch, tid, result.guid);
        }
    }
    std::uint32_t running = kPendingRunning;
    (void)g_pending_state.compare_exchange_strong(running, kPendingEmpty,
        std::memory_order_acq_rel, std::memory_order_acquire);
    pthread_mutex_unlock(&g_osiris_admission_mutex);
}

class LifecycleScope {
public:
    LifecycleScope(const char* function, std::uint64_t tid, bool returns_bool = false)
        : function_(function), tid_(tid), depth_(++g_hook_depth),
          returns_bool_(returns_bool) {
        pthread_mutex_lock(&g_osiris_admission_mutex);
        g_active_lifecycles.fetch_add(1, std::memory_order_acq_rel);
        const std::uint64_t epoch = g_epoch.fetch_add(1, std::memory_order_acq_rel) + 1;
        if (g_monitor_enabled.load(std::memory_order_acquire)) {
            if (g_monitor_follow_reloads.load(std::memory_order_acquire)) {
                g_monitor_dirty.store(true, std::memory_order_release);
            } else {
                g_monitor_enabled.store(false, std::memory_order_release);
                g_monitor_dirty.store(false, std::memory_order_release);
                g_monitor_priority_dirty.store(false, std::memory_order_release);
            }
        }
        std::uint32_t ready = kPendingReady;
        (void)g_pending_state.compare_exchange_strong(ready, kPendingEmpty,
            std::memory_order_acq_rel, std::memory_order_acquire);
        pthread_cond_broadcast(&g_read_condition);
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        LogRecord record = make_record("lifecycle_enter", function_, tid_, epoch, depth_);
        enqueue_record(record);
    }

    ~LifecycleScope() {
        if (active_) finish(false, false);
    }

    void finish_bool(bool value) { finish(true, value); }

private:
    void finish(bool return_available, bool value) {
        if (!active_) return;
        pthread_mutex_lock(&g_osiris_admission_mutex);
        g_active_lifecycles.fetch_sub(1, std::memory_order_acq_rel);
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        LogRecord record = make_record("lifecycle_exit", function_, tid_,
            g_epoch.load(std::memory_order_acquire), depth_);
        if (returns_bool_) {
            record.has_return_info = 1;
            record.return_available = return_available ? 1 : 0;
            if (return_available) record.return_value = value ? 1 : 0;
        }
        enqueue_record(record);
        --g_hook_depth;
        active_ = false;
    }

    const char* function_;
    std::uint64_t tid_;
    std::uint32_t depth_;
    bool returns_bool_;
    bool active_{true};
};




bool parse_decimal_string(NSString* value, std::uint64_t& output) {
    if (![value isKindOfClass:[NSString class]]) return false;
    const NSUInteger length = [value lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
    if (length == 0 || length > 20) return false;
    const char* bytes = [value UTF8String];
    if (bytes == nullptr || std::strlen(bytes) != length) return false;
    std::uint64_t parsed = 0;
    for (NSUInteger i = 0; i < length; ++i) {
        const unsigned char digit = static_cast<unsigned char>(bytes[i]);
        if (digit < '0' || digit > '9') return false;
        const std::uint64_t value_digit = digit - '0';
        if (parsed > (std::numeric_limits<std::uint64_t>::max() - value_digit) / 10) return false;
        parsed = parsed * 10 + value_digit;
    }
    output = parsed;
    return true;
}

bool parse_int32_number(id value, std::int32_t& output) {
    if (![value isKindOfClass:[NSNumber class]]) return false;
    if (CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID()) return false;
    const double number = [value doubleValue];
    if (!std::isfinite(number) || std::trunc(number) != number ||
        number < std::numeric_limits<std::int32_t>::min() ||
        number > std::numeric_limits<std::int32_t>::max()) return false;
    output = static_cast<std::int32_t>(number);
    return true;
}

bool parse_boolean_number(id value, bool& output) {
    if (![value isKindOfClass:[NSNumber class]] ||
        CFGetTypeID((__bridge CFTypeRef)value) != CFBooleanGetTypeID()) return false;
    output = [(NSNumber*)value boolValue];
    return true;
}

bool copy_ascii_request_id(NSString* value, char output[kRequestIdCapacity]) {
    if (![value isKindOfClass:[NSString class]]) return false;
    const NSUInteger length = [value lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
    if (length >= kRequestIdCapacity) return false;
    const char* bytes = [value UTF8String];
    if (bytes == nullptr || std::strlen(bytes) != length) return false;
    for (NSUInteger i = 0; i < length; ++i) {
        const unsigned char byte = static_cast<unsigned char>(bytes[i]);
        if (byte > 0x7f || byte == 0) return false;
    }
    std::memcpy(output, bytes, length);
    output[length] = '\0';
    return true;
}

NSDictionary* error_response(NSString* message) {
    return @{ @"ok": @NO, @"error": message };
}

NSDictionary* last_result_dictionary(const LastResultSnapshot& snapshot) {
    NSString* status = [NSString stringWithUTF8String:
        dos2live::sum_status_name(snapshot.result.status)];
    id output = snapshot.result.status == dos2live::SumStatus::Ok
        ? (id)@(snapshot.result.output)
        : (id)[NSNull null];
    return @{
        @"request_id": [NSString stringWithUTF8String:snapshot.request_id],
        @"tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(snapshot.tid)],
        @"epoch": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(snapshot.epoch)],
        @"a": @(snapshot.a),
        @"b": @(snapshot.b),
        @"status": status ?: @"unknown",
        @"mapping_count": @(snapshot.result.mapping_count),
        @"function_id": @(snapshot.result.function_id),
        @"output": output,
        @"raw_output": @(snapshot.result.output),
        @"output_type": @(snapshot.result.output_type),
        @"query_called": @(snapshot.result.query_called),
        @"query_handled": @(snapshot.result.query_handled),
    };
}

id player_percent_value(const dos2live::PercentValue& value) {
    if (!value.valid || !std::isfinite(value.value)) return [NSNull null];
    return @(static_cast<double>(value.value));
}

NSDictionary* player_percent_native(const dos2live::PercentValue& value,
                                    bool available) {
    return @{
        @"handled": @(value.query_handled),
        @"type": @(value.output_type),
        @"valid": @(available && value.valid && std::isfinite(value.value)),
    };
}

NSDictionary* player_native_result(const dos2live::PlayerStateResult& result,
                                   bool available) {
    const bool host_valid = available && result.host_query_handled &&
        result.guid_length != 0 &&
        result.guid_length < dos2live::kPlayerGuidCapacity && result.guid[0] != '\0';
    return @{
        @"host": @{
            @"handled": @(result.host_query_handled),
            @"type": @(result.guid_output_type),
            @"valid": @(host_valid),
        },
        @"vitality": player_percent_native(result.vitality, available),
        @"armor": player_percent_native(result.armor, available),
        @"magic_armor": player_percent_native(result.magic_armor, available),
        @"mapping_count": @(result.mapping_count),
        @"function_ids": @[@(result.function_ids[0]), @(result.function_ids[1]),
                            @(result.function_ids[2]), @(result.function_ids[3])],
        @"queries_called": @(result.queries_called),
    };
}

// Snapshot readers and writers hold g_osiris_admission_mutex.
PlayerSnapshot load_player_snapshot() {
    return g_player_snapshot;
}

NSDictionary* player_snapshot_dictionary(const PlayerSnapshot& snapshot,
                                         std::uint64_t current_epoch,
                                         bool monitor_enabled,
                                         std::uint64_t monitor_tid,
                                         std::uint32_t interval_ms) {
    const std::uint64_t now = monotonic_ns();
    const bool epoch_current = snapshot.present && snapshot.epoch == current_epoch;
    const bool host_valid = snapshot.result.host_query_handled &&
        snapshot.result.guid_length != 0 &&
        snapshot.result.guid_length < dos2live::kPlayerGuidCapacity &&
        snapshot.result.guid[0] != '\0';
    const bool vitality_valid = snapshot.result.vitality.valid &&
        std::isfinite(snapshot.result.vitality.value);
    const bool mode_current = monitor_enabled
        ? snapshot.tid == monitor_tid && snapshot.mode != PlayerSampleMode::Stopped
        : snapshot.mode == PlayerSampleMode::Manual;
    const bool available = epoch_current && mode_current && host_valid && vitality_valid;
    const bool clock_valid = snapshot.sampled_ns != 0 && now >= snapshot.sampled_ns;
    const std::uint64_t age_ns = clock_valid ? now - snapshot.sampled_ns : 0;
    const std::uint64_t age_ms = age_ns / 1000000ull;
    const std::uint64_t fresh_window_ns = static_cast<std::uint64_t>(
        monitor_enabled ? interval_ms : 2000u) * 1000000ull;
    const bool fresh = available && clock_valid &&
        age_ns <= fresh_window_ns && snapshot.result.status == dos2live::PlayerStatus::Ok;
    const char* status_name = !epoch_current && snapshot.present
        ? "LifecycleChanged"
        : snapshot.mode == PlayerSampleMode::Stopped
            ? "Stopped" : dos2live::player_status_name(snapshot.result.status);
    NSString* status = [NSString stringWithUTF8String:status_name];
    char guid_text[dos2live::kPlayerGuidCapacity]{};
    if (available && host_valid) {
        std::memcpy(guid_text, snapshot.result.guid, snapshot.result.guid_length);
        guid_text[snapshot.result.guid_length] = '\0';
    }
    NSString* guid_string = available && host_valid
        ? [NSString stringWithUTF8String:guid_text] : nil;
    id guid = guid_string != nil ? (id)guid_string : (id)[NSNull null];
    id guid_type = available ? (id)@(snapshot.result.guid_output_type) : (id)[NSNull null];
    id vitality = available ? player_percent_value(snapshot.result.vitality) : (id)[NSNull null];
    id armor = available ? player_percent_value(snapshot.result.armor) : (id)[NSNull null];
    id magic_armor = available ? player_percent_value(snapshot.result.magic_armor) : (id)[NSNull null];
    id age = clock_valid ? (id)@(age_ms) : (id)[NSNull null];
    id native = snapshot.present
        ? (id)player_native_result(snapshot.result, available) : (id)[NSNull null];
    return @{
        @"sequence": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(snapshot.sequence)],
        @"epoch": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(snapshot.epoch)],
        @"tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(snapshot.tid)],
        @"sampled_ns": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(snapshot.sampled_ns)],
        @"age_ms": age,
        @"available": @(available),
        @"fresh": @(fresh),
        @"mode": (snapshot.mode == PlayerSampleMode::Monitor ? @"monitor" :
                  snapshot.mode == PlayerSampleMode::Stopped ? @"stopped" : @"manual"),
        @"status": status ?: @"unknown",
        @"guid": guid ?: (id)[NSNull null],
        @"guid_output_type": guid_type,
        @"vitality_pct": vitality,
        @"armor_pct": armor,
        @"magic_armor_pct": magic_armor,
        @"native_result": native,
    };
}

NSDictionary* party_character_dictionary(const dos2live::PartyCharacterSample& entry) {
    id vitality = entry.vitality_valid
        ? (id)@(static_cast<double>(entry.vitality_pct)) : (id)[NSNull null];
    id armor = entry.armor_valid
        ? (id)@(static_cast<double>(entry.armor_pct)) : (id)[NSNull null];
    id magic_armor = entry.magic_armor_valid
        ? (id)@(static_cast<double>(entry.magic_armor_pct)) : (id)[NSNull null];
    id distance = entry.distance_valid
        ? (id)@(static_cast<double>(entry.distance)) : (id)[NSNull null];
    id vitality_current = entry.vitals.valid ? (id)@(entry.vitals.vitality_current) : (id)[NSNull null];
    id vitality_max = entry.vitals.valid ? (id)@(entry.vitals.vitality_max) : (id)[NSNull null];
    id armor_current = entry.vitals.valid
        ? (id)@(entry.vitals.physical_armor_current) : (id)[NSNull null];
    id armor_max = entry.vitals.valid ? (id)@(entry.vitals.physical_armor_max) : (id)[NSNull null];
    id magic_current = entry.vitals.valid
        ? (id)@(entry.vitals.magic_armor_current) : (id)[NSNull null];
    id magic_max = entry.vitals.valid ? (id)@(entry.vitals.magic_armor_max) : (id)[NSNull null];
    NSString* name = entry.name[0] != '\0'
        ? [NSString stringWithUTF8String:entry.name] : nil;
    NSMutableArray* statuses = [NSMutableArray arrayWithCapacity:entry.status_count];
    for (std::uint32_t i = 0;
         i < entry.status_count && i < dos2live::kFrameStatusLimit; ++i) {
        NSString* status_id = [NSString stringWithUTF8String:entry.statuses[i]];
        if (status_id == nil) {
            continue; // One undecodable id must not fail the whole frame.
        }
        [statuses addObject:status_id];
    }
    return @{
        @"guid": [NSString stringWithUTF8String:entry.guid],
        // Engine stat/template name (e.g. Player_Ifan, Human); display names come
        // from the save through the presenter, never from here.
        @"stat_name": name != nil ? (id)name : (id)[NSNull null],
        @"party": @(entry.party_member),
        @"player": @(entry.player),
        @"enemy": @(entry.enemy),
        @"dead": @(entry.dead),
        @"vitality_pct": vitality,
        @"armor_pct": armor,
        @"magic_armor_pct": magic_armor,
        @"distance": distance,
        @"vitality_current": vitality_current,
        @"vitality_max": vitality_max,
        @"physical_armor_current": armor_current,
        @"physical_armor_max": armor_max,
        @"magic_armor_current": magic_current,
        @"magic_armor_max": magic_max,
        @"statuses": statuses,
        @"statuses_read": @(entry.statuses_read),
    };
}

NSDictionary* status_response() {
    std::uint64_t epoch = 0;
    std::uint32_t active_lifecycles = 0;
    std::uint32_t pending = kPendingEmpty;
    bool monitoring = false;
    bool follow_reloads = false;
    bool monitor_dirty = false;
    std::uint64_t monitor_tid = 0;
    std::uint32_t interval_ms = 250;
    std::uint64_t sample_count = 0;
    std::uint64_t skipped_tid_count = 0;
    std::uint64_t rate_limited_count = 0;
    std::uint64_t pending_count = 0;
    std::uint64_t priority_count = 0;
    std::uint64_t reload_count = 0;
    std::uint64_t rebind_count = 0;
    PlayerSnapshot player{};
    dos2live::PartyFrameResult frame{};
    std::uint64_t frame_sequence = 0;
    std::uint64_t frame_epoch = 0;
    std::uint64_t frame_tid = 0;
    std::uint64_t frame_sampled = 0;
    std::uint32_t candidate_count = 0;
    std::uint32_t nearby_count = 0;
    std::uint64_t scan_count = 0;
    pthread_mutex_lock(&g_osiris_admission_mutex);
    epoch = g_epoch.load(std::memory_order_acquire);
    active_lifecycles = g_active_lifecycles.load(std::memory_order_acquire);
    pending = g_pending_state.load(std::memory_order_acquire);
    monitoring = g_monitor_enabled.load(std::memory_order_acquire);
    follow_reloads = g_monitor_follow_reloads.load(std::memory_order_acquire);
    monitor_dirty = g_monitor_dirty.load(std::memory_order_acquire);
    monitor_tid = g_monitor_tid.load(std::memory_order_acquire);
    interval_ms = g_monitor_interval_ms.load(std::memory_order_acquire);
    sample_count = g_monitor_sample_count.load(std::memory_order_relaxed);
    skipped_tid_count = g_monitor_skipped_tid_count.load(std::memory_order_relaxed);
    rate_limited_count = g_monitor_rate_limited_count.load(std::memory_order_relaxed);
    pending_count = g_monitor_pending_count.load(std::memory_order_relaxed);
    priority_count = g_monitor_priority_count.load(std::memory_order_relaxed);
    reload_count = g_monitor_reload_count.load(std::memory_order_relaxed);
    rebind_count = g_monitor_rebind_count.load(std::memory_order_relaxed);
    player = load_player_snapshot();
    frame = g_party_frame;
    frame_sequence = g_party_frame_sequence.load(std::memory_order_acquire);
    frame_epoch = g_party_frame_epoch.load(std::memory_order_acquire);
    frame_tid = g_party_frame_tid.load(std::memory_order_acquire);
    frame_sampled = g_party_frame_sampled_ns.load(std::memory_order_acquire);
    candidate_count = g_party_candidate_count;
    nearby_count = g_nearby_count;
    scan_count = g_party_scan_count;
    pthread_mutex_unlock(&g_osiris_admission_mutex);

    const std::uint64_t now = monotonic_ns();
    const std::uint64_t last_tid = g_last_event_tid.load(std::memory_order_acquire);
    const std::uint64_t last_ns = g_last_event_ns.load(std::memory_order_acquire);
    const std::uint64_t event_count = g_event_count.load(std::memory_order_acquire);
    const LastResultSnapshot last = load_last_result();
    id last_result = last.present ? (id)last_result_dictionary(last) : (id)[NSNull null];
    id player_snapshot = player_snapshot_dictionary(player, epoch, monitoring,
                                                    monitor_tid, interval_ms);
    NSMutableArray* characters = [NSMutableArray arrayWithCapacity:frame.count];
    for (std::uint32_t i = 0; i < frame.count; ++i) {
        if (frame.characters[i].guid[0] == '\0') continue;
        [characters addObject:party_character_dictionary(frame.characters[i])];
    }
    id characters_age = (frame_sampled != 0 && now >= frame_sampled)
        ? (id)@((now - frame_sampled) / 1000000ull) : (id)[NSNull null];
    return @{
        @"ok": @YES,
        @"ready": @(g_control_ready.load(std::memory_order_acquire)),
        @"log_ready": @(g_log_ready.load(std::memory_order_acquire)),
        @"pid": @(static_cast<int>(getpid())),
        @"clock_ns": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(now)],
        @"main_thread_tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(g_main_thread_tid.load(std::memory_order_acquire))],
        @"epoch": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(epoch)],
        @"event_count": @(event_count),
        @"last_event_tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(last_tid)],
        @"last_event_ns": @(last_ns),
        @"active_lifecycles": @(active_lifecycles),
        @"pending": @(pending == kPendingReady || pending == kPendingRunning || pending == kPendingWriting),
        @"dropped_count": @(g_dropped_records.load(std::memory_order_relaxed)),
        @"player_log_dropped_count": @(g_dropped_player_records.load(std::memory_order_relaxed)),
        @"monitor": @{
            @"enabled": @(monitoring),
            @"tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(monitor_tid)],
            @"interval_ms": @(interval_ms),
            @"follow_reloads": @(follow_reloads),
            @"dirty": @(monitor_dirty),
            @"sample_count": @(sample_count),
            @"skipped_tid_count": @(skipped_tid_count),
            @"rate_limited_count": @(rate_limited_count),
            @"pending_count": @(pending_count),
            @"priority_count": @(priority_count),
            @"reload_count": @(reload_count),
            @"rebind_count": @(rebind_count),
        },
        @"player_snapshot": player_snapshot,
        @"characters": characters,
        @"characters_sequence": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(frame_sequence)],
        @"characters_epoch": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(frame_epoch)],
        @"characters_tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(frame_tid)],
        @"characters_age_ms": characters_age,
        @"characters_candidates": @(static_cast<int>(candidate_count)),
        @"characters_scanned": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(scan_count)],
        @"characters_nearby": @(static_cast<int>(nearby_count)),
        @"last_result": last_result,
    };
}

NSDictionary* read_result_dictionary(const dos2live::ReadResult& result) {
    const dos2live::ReadQuerySpec* spec = dos2live::read_query_spec(result.query_index);
    id value = [NSNull null];
    if (result.valid && result.status == dos2live::ReadStatus::Ok) {
        if (result.output_type == 1) value = @(result.integer);
        else if (result.output_type == 3 && std::isfinite(result.real)) value = @(result.real);
        else if (result.output_type >= 4) {
            NSString* text = [NSString stringWithUTF8String:result.text];
            if (text != nil) value = text;
        }
    }
    return @{
        @"name": spec ? [NSString stringWithUTF8String:spec->name] : @"unknown",
        @"status": [NSString stringWithUTF8String:dos2live::read_status_name(result.status)],
        @"value": value, @"valid": @(result.valid),
        @"output_type": @(result.output_type), @"mapping_count": @(result.mapping_count),
        @"function_id": @(result.function_id), @"query_called": @(result.query_called),
        @"query_handled": @(result.query_handled),
    };
}

bool parse_read_input(id value, std::uint8_t type, dos2live::ReadInput& output) {
    if (type == 1) return parse_int32_number(value, output.integer);
    if (type == 3) {
        if (![value isKindOfClass:[NSNumber class]] ||
            CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID()) return false;
        const double number = [value doubleValue];
        if (!std::isfinite(number) || std::fabs(number) > std::numeric_limits<float>::max()) return false;
        output.real = static_cast<float>(number);
        return true;
    }
    if (type < 4 || ![value isKindOfClass:[NSString class]]) return false;
    NSString* text = (NSString*)value;
    const NSUInteger length = [text lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
    const char* bytes = [text UTF8String];
    if (bytes == nullptr || length >= sizeof(output.text) || std::strlen(bytes) != length) return false;
    std::memcpy(output.text, bytes, length + 1);
    return true;
}

NSDictionary* handle_read_batch(NSDictionary* request, std::uint64_t accepted_ns) {
    PendingRequest parsed{};
    const bool character = [request[@"command"] isEqualToString:@"character_view"];
    const bool inventory = [request[@"command"] isEqualToString:@"inventory_view"];
    const bool pool = [request[@"command"] isEqualToString:@"character_pool"];
    const bool object_view = character || inventory;
    parsed.kind = character ? PendingKind::CharacterRead : inventory ? PendingKind::InventoryView : PendingKind::ReadBatch;
    if (!copy_ascii_request_id(request[@"request_id"], parsed.request_id) ||
        !parse_decimal_string(request[@"expected_tid"], parsed.expected_tid) ||
        !parse_decimal_string(request[@"expected_epoch"], parsed.expected_epoch)) {
        return error_response(@"request_id, expected_tid and expected_epoch are required");
    }
    std::int32_t timeout_ms = 60000;
    if (request[@"timeout_ms"] != nil &&
        (!parse_int32_number(request[@"timeout_ms"], timeout_ms) || timeout_ms < 1 || timeout_ms > 60000)) {
        return error_response(@"timeout_ms must be an integer from 1 to 60000");
    }
    parsed.deadline_ns = accepted_ns + static_cast<std::uint64_t>(timeout_ms) * 1000000ull;
    id queries_value = request[@"queries"];
    if (!object_view && (![queries_value isKindOfClass:[NSArray class]] || [queries_value count] == 0 ||
        [queries_value count] > dos2live::kReadMaxBatch)) return error_response(@"queries must contain 1 to 64 reads");
    NSArray* queries = object_view ? nil : (NSArray*)queries_value;
    pthread_mutex_lock(&g_osiris_admission_mutex);
    NSString* rejection = nil;
    if (g_stopping.load(std::memory_order_acquire)) rejection = @"stopping";
    else if (!g_observation_enabled.load(std::memory_order_acquire) ||
             !g_control_ready.load(std::memory_order_acquire) ||
             !g_log_ready.load(std::memory_order_acquire)) rejection = @"observer or log is not ready";
    else if (parsed.expected_tid == 0) rejection = @"expected_tid must be nonzero";
    else if (parsed.expected_epoch != g_epoch.load(std::memory_order_acquire)) rejection = @"expected_epoch is stale";
    else if (g_active_lifecycles.load(std::memory_order_acquire) != 0) rejection = @"a lifecycle is active";
    else if (g_pending_state.load(std::memory_order_acquire) != kPendingEmpty) rejection = @"a request is already pending";
    if (rejection != nil) {
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return error_response(rejection);
    }
    std::uint32_t count = 0;
    if ((object_view || pool) &&
        !parse_read_input(request[@"guid"], character || pool ? 6 : 5, g_read_requests[0].inputs[0])) {
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return error_response(@"guid must be bounded object GUID text");
    }
    if (pool) {
        // Component-pool enumeration reads game memory only; it never dispatches
        // a StoryEvent, so it runs on this thread like the probes do.  The epoch
        // check above already rejected a reload in flight, and the reader itself
        // does two passes and refuses to answer when they disagree.
        std::unique_ptr<dos2live::CharacterPoolResult> pool_result(
            new (std::nothrow) dos2live::CharacterPoolResult());
        if (pool_result == nullptr) {
            pthread_mutex_unlock(&g_osiris_admission_mutex);
            return error_response(@"pool result allocation failed");
        }
        dos2live::read_character_pool(g_read_requests[0].inputs[0].text, *pool_result);
        const bool live_epoch = parsed.expected_epoch == g_epoch.load(std::memory_order_acquire);
        const char* status_name = dos2live::character_pool_status_name(pool_result->status);
        NSString* status = live_epoch ? [NSString stringWithUTF8String:status_name] : @"LifecycleChanged";
        NSMutableArray* guids = [NSMutableArray arrayWithCapacity:pool_result->guid_count];
        bool guids_ok = true;
        for (std::uint32_t i = 0; i < pool_result->guid_count; ++i) {
            NSString* guid = [NSString stringWithUTF8String:pool_result->guids[i]];
            if (guid == nil) { guids_ok = false; break; }
            [guids addObject:guid];
        }
        NSDictionary* response = nil;
        if (!guids_ok) {
            response = error_response(@"pool guid is not UTF-8");
        } else {
            response = @{@"ok": @YES,
                @"available": @(live_epoch && pool_result->status == dos2live::CharacterPoolStatus::Ok),
                @"status": status,
                @"guid": request[@"guid"],
                @"data": @{@"component_capacity": @(pool_result->component_capacity),
                    @"pool_index": @(pool_result->pool_index),
                    @"pools_valid": @(pool_result->pools_valid),
                    @"components": @(pool_result->pool_components),
                    @"stable_passes": @(pool_result->stable_passes),
                    @"host_found": @(pool_result->host_found),
                    @"duration_ms": @(pool_result->duration_ms),
                    @"guids": guids},
                @"request_id": [NSString stringWithUTF8String:parsed.request_id],
                @"epoch": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(g_epoch.load(std::memory_order_acquire))],
                @"tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(parsed.expected_tid)],
                @"sampled_ns": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(monotonic_ns())],
            };
        }
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return response;
    }
    for (id entry in queries) {
        if (![entry isKindOfClass:[NSDictionary class]] ||
            ![entry[@"name"] isKindOfClass:[NSString class]] ||
            ![entry[@"inputs"] isKindOfClass:[NSArray class]]) {
            rejection = @"each read requires a name and inputs array";
            break;
        }
        NSString* name = entry[@"name"];
        const char* name_bytes = [name UTF8String];
        const dos2live::ReadQuerySpec* spec = name_bytes && std::strlen(name_bytes) ==
            [name lengthOfBytesUsingEncoding:NSUTF8StringEncoding]
            ? dos2live::find_read_query(name_bytes) : nullptr;
        if (spec == nullptr) { rejection = @"query is not in the read-only allowlist"; break; }
        NSArray* inputs = entry[@"inputs"];
        if ([inputs count] != spec->input_count) { rejection = @"query input count does not match"; break; }
        dos2live::ReadRequest& target = g_read_requests[count];
        target.query_index = spec->index;
        for (std::uint32_t i = 0; i < spec->input_count; ++i) {
            if (!parse_read_input(inputs[i], spec->input_types[i], target.inputs[i])) {
                rejection = @"query input type or text length does not match";
                break;
            }
        }
        if (rejection != nil) break;
        ++count;
    }
    if (rejection != nil) {
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return error_response(rejection);
    }
    g_read_count = object_view ? 1 : count;
    g_read_complete = false;
    g_pending_request = parsed;
    g_pending_state.store(kPendingReady, std::memory_order_release);
    const std::uint64_t deadline = parsed.deadline_ns;
    int wait_status = 0;
    while (!g_read_complete && parsed.expected_epoch == g_epoch.load(std::memory_order_acquire) &&
           !g_stopping.load(std::memory_order_acquire) && wait_status == 0) {
        const std::uint64_t now = monotonic_ns();
        if (now >= deadline) break;
        const std::uint64_t remaining = deadline - now;
        timespec wait_time{};
        wait_time.tv_sec = static_cast<time_t>(remaining / 1000000000ull);
        wait_time.tv_nsec = static_cast<long>(remaining % 1000000000ull);
        wait_status = pthread_cond_timedwait_relative_np(&g_read_condition, &g_osiris_admission_mutex, &wait_time);
    }
    if (!g_read_complete || g_read_sampled_ns >= deadline) {
        std::uint32_t ready = kPendingReady;
        (void)g_pending_state.compare_exchange_strong(ready, kPendingEmpty,
            std::memory_order_acq_rel, std::memory_order_acquire);
        rejection = g_stopping.load(std::memory_order_acquire) ? @"observer stopped during read" :
            parsed.expected_epoch != g_epoch.load(std::memory_order_acquire)
                ? @"lifecycle changed during read batch" : @"read request exceeded its wait budget";
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return error_response(rejection);
    }
    const std::uint64_t now = monotonic_ns();
    const bool current = g_read_epoch == parsed.expected_epoch && g_read_tid == parsed.expected_tid &&
        g_read_epoch == g_epoch.load(std::memory_order_acquire);
    if (inventory) {
        const bool available = current && g_inventory_native.complete &&
            g_inventory_native.status == dos2live::NativeInventorySnapshotStatus::Ok;
        id data = [NSNull null];
        if (available) {
            NSMutableArray* items = [NSMutableArray arrayWithCapacity:g_inventory_native.item_count];
            for (std::uint32_t i = 0; i < g_inventory_native.item_count; ++i) {
                NSString* item_id = [NSString stringWithUTF8String:g_inventory_native.items[i].id];
                if (item_id == nil) {
                    pthread_mutex_unlock(&g_osiris_admission_mutex);
                    return error_response(@"native inventory GUID is not UTF-8");
                }
                [items addObject:item_id];
            }
            data = @{@"item_ids": items, @"inventory_present": @(g_inventory_native.inventory_present)};
        }
        NSDictionary* response = @{@"ok": @YES, @"available": @(available), @"complete": @(available),
            @"status": current ? [NSString stringWithUTF8String:dos2live::native_inventory_snapshot_status_name(g_inventory_native.status)] : @"LifecycleChanged",
            @"guid": request[@"guid"], @"data": data,
            @"request_id": [NSString stringWithUTF8String:parsed.request_id],
            @"epoch": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(g_read_epoch)],
            @"tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(g_read_tid)],
            @"sampled_ns": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(g_read_sampled_ns)],
            @"clock_ns": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(now)],
            @"age_ms": @((now - g_read_sampled_ns) / 1000000ull)};
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return response;
    }
    if (character) {
        const bool available = current && g_character_native.status == dos2live::CharacterNativeSnapshotStatus::Ok;
        id data = [NSNull null];
        if (available) {
            NSMutableArray* skills = [NSMutableArray arrayWithCapacity:g_character_native.skill_count];
            NSMutableArray* statuses = [NSMutableArray arrayWithCapacity:g_character_native.status_count];
            for (std::uint32_t i = 0; i < g_character_native.skill_count; ++i) {
                const auto& skill = g_character_native.skills[i];
                NSString* skill_id = [NSString stringWithUTF8String:skill.id];
                if (skill_id == nil) {
                    pthread_mutex_unlock(&g_osiris_admission_mutex);
                    return error_response(@"native skill id is not UTF-8");
                }
                [skills addObject:@{@"id": skill_id, @"skill_object_present": @(skill.skill_object_present),
                    @"active_cooldown": skill.skill_object_present ? (id)@(skill.active_cooldown) : (id)[NSNull null],
                    @"activation_state": skill.skill_object_present ? (id)@(skill.activation_state) : (id)[NSNull null],
                    @"learned_state": skill.skill_object_present ? (id)@(skill.learned_state) : (id)[NSNull null],
                    @"zero_memory_state": skill.skill_object_present ? (id)@(skill.zero_memory_state) : (id)[NSNull null]}];
            }
            for (std::uint32_t i = 0; i < g_character_native.status_count; ++i) {
                const auto& status = g_character_native.statuses[i];
                NSString* status_id = [NSString stringWithUTF8String:status.id];
                if (status_id == nil) {
                    pthread_mutex_unlock(&g_osiris_admission_mutex);
                    return error_response(@"native status id is not UTF-8");
                }
                [statuses addObject:@{@"id": status_id, @"flags_88": @(status.flags_88)}];
            }
            data = @{@"vitality_current": @(g_character_native.vitality_current),
                @"vitality_max": @(g_character_native.vitality_max),
                @"physical_armor_current": @(g_character_native.physical_armor_current),
                @"physical_armor_max": @(g_character_native.physical_armor_max),
                @"magic_armor_current": @(g_character_native.magic_armor_current),
                @"magic_armor_max": @(g_character_native.magic_armor_max),
                @"skill_manager_present": @(g_character_native.skill_manager_present),
                @"status_manager_present": @(g_character_native.status_manager_present),
                @"skills": skills, @"statuses": statuses};
        }
        NSDictionary* response = @{@"ok": @YES, @"available": @(available),
            @"status": current ? [NSString stringWithUTF8String:dos2live::character_native_snapshot_status_name(g_character_native.status)] : @"LifecycleChanged",
            @"guid": request[@"guid"], @"data": data,
            @"request_id": [NSString stringWithUTF8String:parsed.request_id],
            @"epoch": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(g_read_epoch)],
            @"tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(g_read_tid)],
            @"sampled_ns": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(g_read_sampled_ns)],
            @"clock_ns": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(now)],
            @"age_ms": @((now - g_read_sampled_ns) / 1000000ull)};
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return response;
    }
    if (!current) {
        for (std::uint32_t i = 0; i < count; ++i) {
            g_read_results[i].valid = false;
            g_read_results[i].status = dos2live::ReadStatus::LifecycleChanged;
        }
    }
    NSMutableArray* results = [NSMutableArray arrayWithCapacity:count];
    for (std::uint32_t i = 0; i < count; ++i) [results addObject:read_result_dictionary(g_read_results[i])];
    NSDictionary* response = @{
        @"ok": @YES, @"request_id": [NSString stringWithUTF8String:parsed.request_id],
        @"epoch": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(g_read_epoch)],
        @"tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(g_read_tid)],
        @"sampled_ns": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(g_read_sampled_ns)],
        @"clock_ns": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(now)],
        @"available": @(current),
        @"age_ms": @((now - g_read_sampled_ns) / 1000000ull), @"results": results,
    };
    pthread_mutex_unlock(&g_osiris_admission_mutex);
    return response;
}

NSDictionary* handle_request(NSDictionary* request, bool& stop_after_reply) {
    if (![request isKindOfClass:[NSDictionary class]]) {
        return error_response(@"request must be a JSON object");
    }
    id command_value = [request objectForKey:@"command"];
    if (![command_value isKindOfClass:[NSString class]]) {
        return error_response(@"command must be a string");
    }
    NSString* command = (NSString*)command_value;
    if ([command isEqualToString:@"status"]) return status_response();

    if ([command isEqualToString:@"integer_sum"]) {
        PendingRequest parsed{};
        if (!copy_ascii_request_id([request objectForKey:@"request_id"], parsed.request_id)) {
            return error_response(@"request_id must be at most 64 ASCII bytes");
        }
        if (!parse_int32_number([request objectForKey:@"a"], parsed.a) ||
            !parse_int32_number([request objectForKey:@"b"], parsed.b)) {
            return error_response(@"a and b must be int32 JSON integers");
        }
        const std::int64_t sum = static_cast<std::int64_t>(parsed.a) + parsed.b;
        if (sum < std::numeric_limits<std::int32_t>::min() ||
            sum > std::numeric_limits<std::int32_t>::max()) {
            return error_response(@"a + b overflows int32");
        }
        if (!parse_decimal_string([request objectForKey:@"expected_tid"], parsed.expected_tid) ||
            !parse_decimal_string([request objectForKey:@"expected_epoch"], parsed.expected_epoch)) {
            return error_response(@"expected_tid and expected_epoch must be decimal strings");
        }

        NSString* rejection = nil;
        pthread_mutex_lock(&g_osiris_admission_mutex);
        if (g_stopping.load(std::memory_order_acquire)) {
            rejection = @"stopping";
        } else if (!g_observation_enabled.load(std::memory_order_acquire) ||
                   !g_control_ready.load(std::memory_order_acquire) ||
                   !g_log_ready.load(std::memory_order_acquire)) {
            rejection = @"observer or log is not ready";
        } else if (parsed.expected_tid == 0) {
            rejection = @"expected_tid must be nonzero";
        } else if (parsed.expected_epoch != g_epoch.load(std::memory_order_acquire)) {
            rejection = @"expected_epoch is stale";
        } else if (g_active_lifecycles.load(std::memory_order_acquire) != 0) {
            rejection = @"a lifecycle is active";
        } else if (g_pending_state.load(std::memory_order_acquire) != kPendingEmpty) {
            rejection = @"a request is already pending";
        } else {
            g_pending_state.store(kPendingWriting, std::memory_order_release);
            g_pending_request = parsed;
            const bool still_valid = !g_stopping.load(std::memory_order_acquire) &&
                g_observation_enabled.load(std::memory_order_acquire) &&
                g_control_ready.load(std::memory_order_acquire) &&
                g_log_ready.load(std::memory_order_acquire) &&
                parsed.expected_epoch == g_epoch.load(std::memory_order_acquire) &&
                g_active_lifecycles.load(std::memory_order_acquire) == 0;
            if (still_valid) {
                g_pending_state.store(kPendingReady, std::memory_order_release);
            } else {
                g_pending_state.store(kPendingEmpty, std::memory_order_release);
                rejection = @"request admission became stale";
            }
        }
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        if (rejection != nil) return error_response(rejection);
        return @{ @"ok": @YES, @"accepted": @YES,
                  @"request_id": [NSString stringWithUTF8String:parsed.request_id] };
    }

    if ([command isEqualToString:@"player_sample"]) {
        PendingRequest parsed{};
        parsed.kind = PendingKind::PlayerSample;
        if (!copy_ascii_request_id([request objectForKey:@"request_id"], parsed.request_id)) {
            return error_response(@"request_id must be at most 64 ASCII bytes");
        }
        if (!parse_decimal_string([request objectForKey:@"expected_tid"], parsed.expected_tid) ||
            !parse_decimal_string([request objectForKey:@"expected_epoch"], parsed.expected_epoch)) {
            return error_response(@"expected_tid and expected_epoch must be decimal strings");
        }
        std::int32_t timeout_ms = 60000;
        if (request[@"timeout_ms"] != nil &&
            (!parse_int32_number(request[@"timeout_ms"], timeout_ms) || timeout_ms < 1 || timeout_ms > 60000)) {
            return error_response(@"timeout_ms must be an integer from 1 to 60000");
        }
        parsed.deadline_ns = monotonic_ns() + static_cast<std::uint64_t>(timeout_ms) * 1000000ull;
        NSString* rejection = nil;
        pthread_mutex_lock(&g_osiris_admission_mutex);
        if (g_stopping.load(std::memory_order_acquire)) {
            rejection = @"stopping";
        } else if (!g_observation_enabled.load(std::memory_order_acquire) ||
                   !g_control_ready.load(std::memory_order_acquire) ||
                   !g_log_ready.load(std::memory_order_acquire)) {
            rejection = @"observer or log is not ready";
        } else if (parsed.expected_tid == 0) {
            rejection = @"expected_tid must be nonzero";
        } else if (parsed.expected_epoch != g_epoch.load(std::memory_order_acquire)) {
            rejection = @"expected_epoch is stale";
        } else if (g_active_lifecycles.load(std::memory_order_acquire) != 0) {
            rejection = @"a lifecycle is active";
        } else if (g_pending_state.load(std::memory_order_acquire) != kPendingEmpty) {
            rejection = @"a request is already pending";
        } else {
            g_pending_state.store(kPendingWriting, std::memory_order_release);
            g_pending_request = parsed;
            const bool still_valid = !g_stopping.load(std::memory_order_acquire) &&
                g_observation_enabled.load(std::memory_order_acquire) &&
                g_control_ready.load(std::memory_order_acquire) &&
                g_log_ready.load(std::memory_order_acquire) &&
                parsed.expected_epoch == g_epoch.load(std::memory_order_acquire) &&
                g_active_lifecycles.load(std::memory_order_acquire) == 0;
            if (still_valid) g_pending_state.store(kPendingReady, std::memory_order_release);
            else {
                g_pending_state.store(kPendingEmpty, std::memory_order_release);
                rejection = @"request admission became stale";
            }
        }
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        if (rejection != nil) return error_response(rejection);
        return @{@"ok": @YES, @"accepted": @YES,
                 @"request_id": [NSString stringWithUTF8String:parsed.request_id]};
    }

    if ([command isEqualToString:@"monitor_start"]) {
        std::uint64_t expected_tid = 0;
        std::uint64_t expected_epoch = 0;
        std::int32_t interval = 250;
        bool follow_reloads = false;
        id interval_value = [request objectForKey:@"interval_ms"];
        if (!parse_decimal_string([request objectForKey:@"expected_tid"], expected_tid) ||
            !parse_decimal_string([request objectForKey:@"expected_epoch"], expected_epoch)) {
            return error_response(@"expected_tid and expected_epoch must be decimal strings");
        }
        if (interval_value != nil && !parse_int32_number(interval_value, interval)) {
            return error_response(@"interval_ms must be an integer from 100 through 2000");
        }
        if (interval < 100 || interval > 2000) {
            return error_response(@"interval_ms must be an integer from 100 through 2000");
        }
        if (!parse_boolean_number([request objectForKey:@"follow_reloads"], follow_reloads)) {
            return error_response(@"follow_reloads must be a JSON boolean");
        }

        NSString* rejection = nil;
        PlayerSnapshot initial{};
        pthread_mutex_lock(&g_osiris_admission_mutex);
        if (g_stopping.load(std::memory_order_acquire)) {
            rejection = @"stopping";
        } else if (!g_observation_enabled.load(std::memory_order_acquire) ||
                   !g_control_ready.load(std::memory_order_acquire) ||
                   !g_log_ready.load(std::memory_order_acquire)) {
            rejection = @"observer or log is not ready";
        } else if (expected_tid == 0) {
            rejection = @"expected_tid must be nonzero";
        } else if (expected_epoch != g_epoch.load(std::memory_order_acquire)) {
            rejection = @"expected_epoch is stale";
        } else if (g_active_lifecycles.load(std::memory_order_acquire) != 0) {
            rejection = @"a lifecycle is active";
        } else if (g_monitor_enabled.load(std::memory_order_acquire)) {
            rejection = @"monitor is already running";
        } else if (g_pending_state.load(std::memory_order_acquire) != kPendingEmpty) {
            rejection = @"a request is pending";
        } else {
            initial = load_player_snapshot();
            const bool successful = initial.present && initial.mode == PlayerSampleMode::Manual &&
                initial.epoch == expected_epoch && initial.tid == expected_tid &&
                initial.result.status == dos2live::PlayerStatus::Ok &&
                initial.result.host_query_handled && initial.result.guid_length != 0 &&
                initial.result.guid_length < dos2live::kPlayerGuidCapacity &&
                initial.result.guid[0] != '\0' &&
                initial.result.vitality.valid && std::isfinite(initial.result.vitality.value);
            if (!successful) {
                rejection = @"a successful player_sample for this TID and epoch is required";
            } else {
                g_monitor_tid.store(expected_tid, std::memory_order_release);
                g_monitor_candidate_tid.store(0, std::memory_order_release);
                g_monitor_candidate_skips.store(0, std::memory_order_release);
                g_monitor_epoch.store(expected_epoch, std::memory_order_release);
                g_monitor_interval_ms.store(static_cast<std::uint32_t>(interval), std::memory_order_release);
                g_monitor_follow_reloads.store(follow_reloads, std::memory_order_release);
                g_monitor_last_sample_ns.store(initial.sampled_ns, std::memory_order_release);
                g_monitor_dirty.store(false, std::memory_order_release);
                g_monitor_priority_dirty.store(false, std::memory_order_release);
                g_monitor_sample_count.store(0, std::memory_order_relaxed);
                g_monitor_skipped_tid_count.store(0, std::memory_order_relaxed);
                g_monitor_rate_limited_count.store(0, std::memory_order_relaxed);
                g_monitor_pending_count.store(0, std::memory_order_relaxed);
                g_monitor_priority_count.store(0, std::memory_order_relaxed);
                g_monitor_reload_count.store(0, std::memory_order_relaxed);
                g_monitor_rebind_count.store(0, std::memory_order_relaxed);
                g_monitor_enabled.store(true, std::memory_order_release);
            }
        }
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        if (rejection != nil) return error_response(rejection);
        return @{@"ok": @YES, @"monitoring": @YES,
                 @"tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(expected_tid)],
                 @"epoch": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(expected_epoch)],
                 @"interval_ms": @(interval), @"follow_reloads": @(follow_reloads)};
    }

    if ([command isEqualToString:@"monitor_stop"]) {
        pthread_mutex_lock(&g_osiris_admission_mutex);
        const bool was_running = g_monitor_enabled.exchange(false, std::memory_order_acq_rel);
        if (was_running && g_player_snapshot.present) {
            g_player_snapshot.mode = PlayerSampleMode::Stopped;
        }
        g_monitor_dirty.store(false, std::memory_order_release);
        g_monitor_priority_dirty.store(false, std::memory_order_release);
        g_monitor_candidate_tid.store(0, std::memory_order_release);
        g_monitor_candidate_skips.store(0, std::memory_order_release);
        g_party_frame = dos2live::PartyFrameResult{};
        g_party_frame_sequence.fetch_add(1, std::memory_order_release);
        g_party_frame_epoch.store(0, std::memory_order_release);
        g_party_frame_sampled_ns.store(0, std::memory_order_release);
        g_party_frame_next_ns = 0;
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return @{@"ok": @YES, @"monitoring": @NO, @"stopped": @(was_running)};
    }

    if ([command isEqualToString:@"monitor_refresh"]) {
        // Re-resolve the function-id mapping for the current story and point the
        // running monitor at the thread that currently dispatches Events. This
        // repairs a monitor that outlived a reload or a dispatch-thread change
        // without restarting the game or re-priming a manual sample.
        NSString* rejection = nil;
        std::uint64_t tid = 0;
        std::uint64_t epoch = 0;
        pthread_mutex_lock(&g_osiris_admission_mutex);
        if (g_stopping.load(std::memory_order_acquire)) {
            rejection = @"stopping";
        } else if (!g_observation_enabled.load(std::memory_order_acquire) ||
                   !g_control_ready.load(std::memory_order_acquire) ||
                   !g_log_ready.load(std::memory_order_acquire)) {
            rejection = @"observer or log is not ready";
        } else if (!g_monitor_enabled.load(std::memory_order_acquire)) {
            rejection = @"monitor is not running";
        } else if (g_active_lifecycles.load(std::memory_order_acquire) != 0) {
            rejection = @"a lifecycle is active";
        } else {
            tid = g_last_event_tid.load(std::memory_order_acquire);
            epoch = g_epoch.load(std::memory_order_acquire);
            if (tid == 0) {
                rejection = @"no event thread has been observed";
            } else {
                dos2live::invalidate_player_mappings();
                g_monitor_tid.store(tid, std::memory_order_release);
                g_monitor_candidate_tid.store(0, std::memory_order_release);
                g_monitor_candidate_skips.store(0, std::memory_order_release);
                g_monitor_dirty.store(true, std::memory_order_release);
                g_monitor_priority_dirty.store(true, std::memory_order_release);
                g_monitor_rebind_count.fetch_add(1, std::memory_order_relaxed);
            }
        }
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        if (rejection != nil) return error_response(rejection);
        return @{@"ok": @YES,
                 @"tid": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(tid)],
                 @"epoch": [NSString stringWithFormat:@"%llu", static_cast<unsigned long long>(epoch)],
                 @"refreshed": @YES};
    }

    if ([command isEqualToString:@"party_watch"]) {
        // The caller supplies the party GUIDs and a candidate list from the save;
        // the event stream supplies whatever else it sees. A request without a
        // "candidates" field only replaces the watched party: the seeded party
        // arrives before the save has been ranked for distance, and rewinding the
        // nearby pool then would empty the nearby section and restart its scan.
        id guids_value = [request objectForKey:@"guids"];
        if (![guids_value isKindOfClass:[NSArray class]]) {
            return error_response(@"guids must be an array of character GUID strings");
        }
        id candidates_value = [request objectForKey:@"candidates"];
        const bool replace_candidates = candidates_value != nil;
        if (replace_candidates && ![candidates_value isKindOfClass:[NSArray class]]) {
            return error_response(@"candidates must be an array of character GUID strings");
        }
        NSArray* guids = (NSArray*)guids_value;
        NSArray* candidates = replace_candidates ? (NSArray*)candidates_value : @[];
        if ([guids count] > kPartyWatchCapacity) {
            return error_response(@"at most 8 party GUIDs are supported");
        }
        if ([candidates count] > kNearbyCandidateCapacity) {
            return error_response(@"at most 256 candidate GUIDs are supported");
        }
        char parsed[kPartyWatchCapacity][kGuidTextCapacity]{};
        char parsed_candidates[kNearbyCandidateCapacity][kGuidTextCapacity]{};
        std::uint32_t count = 0;
        std::uint32_t candidate_count = 0;
        for (id value in guids) {
            if (![value isKindOfClass:[NSString class]]) {
                return error_response(@"guids must be an array of character GUID strings");
            }
            const char* text = [(NSString*)value UTF8String];
            if (!valid_character_guid(text)) {
                return error_response(@"each guid must be a character GUID");
            }
            copy_text(parsed[count], sizeof(parsed[count]), text);
            ++count;
        }
        for (id value in candidates) {
            if (![value isKindOfClass:[NSString class]]) {
                return error_response(@"candidates must be an array of character GUID strings");
            }
            const char* text = [(NSString*)value UTF8String];
            if (!valid_character_guid(text)) {
                return error_response(@"each candidate must be a character GUID");
            }
            bool duplicate = false;
            for (std::uint32_t i = 0; i < candidate_count; ++i) {
                if (std::strcmp(parsed_candidates[i], text) == 0) {
                    duplicate = true;
                    break;
                }
            }
            if (duplicate) continue;
            copy_text(parsed_candidates[candidate_count],
                sizeof(parsed_candidates[candidate_count]), text);
            ++candidate_count;
        }
        pthread_mutex_lock(&g_osiris_admission_mutex);
        std::memcpy(g_party_watch_guids, parsed, sizeof(parsed));
        g_party_watch_count = count;
        if (replace_candidates) {
            std::memcpy(g_party_candidates, parsed_candidates, sizeof(parsed_candidates));
            g_party_candidate_count = candidate_count;
            g_party_candidate_cursor = 0;
            g_party_scan_count = 0;
            g_nearby_count = 0;
        }
        const std::uint32_t kept_candidates = g_party_candidate_count;
        g_party_frame_next_ns = 0;
        pthread_mutex_unlock(&g_osiris_admission_mutex);
        return @{@"ok": @YES, @"count": @(static_cast<int>(count)),
                 @"candidates": @(static_cast<int>(kept_candidates)),
                 @"candidates_replaced": @(replace_candidates)};
    }

    if ([command isEqualToString:@"stop"]) {
        g_stopping.store(true, std::memory_order_release);
        stop_after_reply = true;
        return @{ @"ok": @YES, @"stopping": @YES };
    }
    return error_response(@"unknown command");
}

bool wait_socket_ready(int fd, short events, std::uint64_t deadline) {
    for (;;) {
        const std::uint64_t now = monotonic_ns();
        if (now >= deadline) return false;
        const int remaining_ms = static_cast<int>((deadline - now + 999999ull) / 1000000ull);
        pollfd descriptor{fd, events, 0};
        const int result = ::poll(&descriptor, 1, remaining_ms);
        if (result > 0) return (descriptor.revents & events) != 0;
        if (result == 0 || errno != EINTR) return false;
    }
}

bool send_all(int fd, const char* bytes, std::size_t length, std::uint64_t deadline) {
    std::size_t sent = 0;
    while (sent < length) {
        if (monotonic_ns() >= deadline) return false;
        ssize_t amount = ::send(fd, bytes + sent, length - sent, 0);
        if (amount < 0) {
            if (errno == EINTR) continue;
            if ((errno == EAGAIN || errno == EWOULDBLOCK) &&
                wait_socket_ready(fd, POLLOUT, deadline)) continue;
            return false;
        }
        if (amount == 0) return false;
        sent += static_cast<std::size_t>(amount);
    }
    return true;
}

bool send_json_line(int fd, NSDictionary* object) {
    const std::uint64_t deadline = monotonic_ns() + kRpcTransportTimeoutNs;
    NSError* error = nil;
    NSData* data = [NSJSONSerialization dataWithJSONObject:object
        options:NSJSONWritingFragmentsAllowed error:&error];
    if (data == nil) {
        static constexpr char failure[] = "{\"ok\":false,\"error\":\"json encoding failed\"}\n";
        return send_all(fd, failure, sizeof(failure) - 1, deadline);
    }
    return send_all(fd, static_cast<const char*>([data bytes]), [data length], deadline) &&
           send_all(fd, "\n", 1, deadline);
}

enum class LineRead { Line, Closed, TooLong, Error };

LineRead receive_line(int fd, char* buffer, std::size_t capacity) {
    const std::uint64_t deadline = monotonic_ns() + kRpcTransportTimeoutNs;
    std::size_t length = 0;
    while (length + 1 < capacity) {
        if (monotonic_ns() >= deadline) return LineRead::Error;
        char* start = buffer + length;
        const ssize_t amount = ::recv(fd, start, capacity - length - 1, 0);
        if (amount == 0) return length == 0 ? LineRead::Closed : LineRead::Error;
        if (amount < 0) {
            if (errno == EINTR) continue;
            if ((errno == EAGAIN || errno == EWOULDBLOCK) &&
                wait_socket_ready(fd, POLLIN, deadline)) continue;
            return LineRead::Error;
        }
        char* newline = static_cast<char*>(std::memchr(start, '\n', static_cast<std::size_t>(amount)));
        const std::size_t used = newline ? static_cast<std::size_t>(newline - start)
                                         : static_cast<std::size_t>(amount);
        if (std::memchr(start, '\0', used) != nullptr) return LineRead::Error;
        if (newline != nullptr) {
            if (newline != buffer && newline[-1] == '\r') --newline;
            *newline = '\0';
            return LineRead::Line;
        }
        length += static_cast<std::size_t>(amount);
    }
    buffer[capacity - 1] = '\0';
    return LineRead::TooLong;
}

bool is_read_rpc(id request) {
    if (![request isKindOfClass:[NSDictionary class]]) return false;
    id command = request[@"command"];
    if (![command isKindOfClass:[NSString class]]) return false;
    return [command isEqualToString:@"read_batch"] ||
        [command isEqualToString:@"character_view"] ||
        [command isEqualToString:@"inventory_view"] ||
        [command isEqualToString:@"character_pool"];
}

bool dispatch_read_rpc(int client, NSDictionary* request) {
    pthread_mutex_lock(&g_read_rpc_mutex);
    if (g_read_rpc_client >= 0 || g_stopping.load(std::memory_order_acquire)) {
        pthread_mutex_unlock(&g_read_rpc_mutex);
        return false;
    }
    g_read_rpc_client = client;
    g_read_rpc_request = request;
    g_read_rpc_accepted_ns = monotonic_ns();
    pthread_cond_signal(&g_read_rpc_condition);
    pthread_mutex_unlock(&g_read_rpc_mutex);
    return true;
}

void* read_rpc_thread(void*) {
    for (;;) {
        @autoreleasepool {
            pthread_mutex_lock(&g_read_rpc_mutex);
            while (g_read_rpc_client < 0 && !g_stopping.load(std::memory_order_acquire)) {
                pthread_cond_wait(&g_read_rpc_condition, &g_read_rpc_mutex);
            }
            if (g_read_rpc_client < 0) {
                pthread_mutex_unlock(&g_read_rpc_mutex);
                return nullptr;
            }
            const int client = g_read_rpc_client;
            NSDictionary* request = g_read_rpc_request;
            const std::uint64_t accepted_ns = g_read_rpc_accepted_ns;
            pthread_mutex_unlock(&g_read_rpc_mutex);

            NSDictionary* reply = handle_read_batch(request, accepted_ns);
            // The reply owns its copied data. Release the slot before the client
            // can receive it and submit the next batch; never clear a later job.
            pthread_mutex_lock(&g_read_rpc_mutex);
            g_read_rpc_request = nil;
            g_read_rpc_client = -1;
            pthread_mutex_unlock(&g_read_rpc_mutex);
            (void)send_json_line(client, reply);
            (void)::close(client);
        }
    }
}

void begin_stop() {
    g_stopping.store(true, std::memory_order_release);
    g_observation_enabled.store(false, std::memory_order_release);
    g_logging_enabled.store(false, std::memory_order_release);
    g_control_ready.store(false, std::memory_order_release);
    pthread_mutex_lock(&g_osiris_admission_mutex);
    std::uint32_t ready = kPendingReady;
    (void)g_pending_state.compare_exchange_strong(ready, kPendingEmpty,
        std::memory_order_acq_rel, std::memory_order_acquire);
    pthread_cond_broadcast(&g_read_condition);
    pthread_mutex_unlock(&g_osiris_admission_mutex);
    pthread_mutex_lock(&g_read_rpc_mutex);
    pthread_cond_broadcast(&g_read_rpc_condition);
    pthread_mutex_unlock(&g_read_rpc_mutex);
}

void* logger_thread(void*) {
    const int fd = ::open(g_log_path, O_WRONLY | O_CREAT | O_APPEND
#ifdef O_CLOEXEC
                          | O_CLOEXEC
#endif
#ifdef O_NOFOLLOW
                          | O_NOFOLLOW
#endif
                          , 0600);
    if (fd < 0) {
        g_log_ready.store(false, std::memory_order_release);
        g_logging_enabled.store(false, std::memory_order_release);
        return nullptr;
    }
    if (fchmod(fd, S_IRUSR | S_IWUSR) != 0) {
        (void)::close(fd);
        g_log_ready.store(false, std::memory_order_release);
        g_logging_enabled.store(false, std::memory_order_release);
        return nullptr;
    }
    g_log_ready.store(true, std::memory_order_release);
    static char batch[160 * 1024];
    for (;;) {
        std::size_t used = 0;
        std::size_t regular_count = 0;
        while (regular_count < 32 && used + 2048 <= sizeof(batch)) {
            LogRecord record{};
            if (!ring_pop(record)) break;
            used += format_record_json(batch + used, sizeof(batch) - used, record);
            ++regular_count;
        }
        std::size_t player_count = 0;
        while (player_count < 8 && used + 8192 <= sizeof(batch)) {
            PlayerLogRecord record{};
            if (!player_log_pop(record)) break;
            used += format_player_log_json(batch + used, sizeof(batch) - used, record);
            ++player_count;
        }
        if (used != 0) {
            (void)write_all(fd, batch, used);
            continue;
        }
        if (g_stopping.load(std::memory_order_acquire) &&
            !g_observation_enabled.load(std::memory_order_acquire) &&
            g_observer_calls.load(std::memory_order_acquire) == 0 &&
            !player_log_pending()) break;
        usleep(5000);
    }
    const std::uint64_t dropped = g_dropped_records.load(std::memory_order_relaxed);
    const std::uint64_t player_dropped =
        g_dropped_player_records.load(std::memory_order_relaxed);
    char marker[192];
    int count = std::snprintf(marker, sizeof(marker),
        "{\"kind\":\"observer_stopped\",\"dropped\":%llu,\"player_log_dropped\":%llu}\n",
        static_cast<unsigned long long>(dropped),
        static_cast<unsigned long long>(player_dropped));
    if (count > 0) (void)write_all(fd, marker,
        static_cast<std::size_t>(count) < sizeof(marker)
            ? static_cast<std::size_t>(count) : sizeof(marker) - 1);
    (void)::close(fd);
    g_log_ready.store(false, std::memory_order_release);
    return nullptr;
}

void* control_thread(void*) {
    if (g_socket_path[0] == '\0') return nullptr;
    sockaddr_un address{};
    address.sun_family = AF_UNIX;
    copy_text(address.sun_path, sizeof(address.sun_path), g_socket_path);

    struct stat existing{};
    if (lstat(g_socket_path, &existing) == 0) {
        if (!S_ISSOCK(existing.st_mode) || existing.st_uid != geteuid() ||
            unlink(g_socket_path) != 0) return nullptr;
    } else if (errno != ENOENT) {
        return nullptr;
    }

    const int listener = ::socket(AF_UNIX, SOCK_STREAM, 0);
    if (listener < 0) return nullptr;
#ifdef SO_NOSIGPIPE
    int no_sigpipe = 1;
    (void)setsockopt(listener, SOL_SOCKET, SO_NOSIGPIPE, &no_sigpipe, sizeof(no_sigpipe));
#endif
    const socklen_t address_length = static_cast<socklen_t>(
        offsetof(sockaddr_un, sun_path) + std::strlen(address.sun_path) + 1);
    if (::bind(listener, reinterpret_cast<sockaddr*>(&address), address_length) != 0 ||
        chmod(g_socket_path, S_IRUSR | S_IWUSR) != 0 ||
        ::listen(listener, 8) != 0) {
        (void)::close(listener);
        (void)unlink(g_socket_path);
        return nullptr;
    }
    pthread_t read_thread{};
    if (pthread_create(&read_thread, nullptr, read_rpc_thread, nullptr) != 0) {
        begin_stop();
        (void)::close(listener);
        (void)unlink(g_socket_path);
        return nullptr;
    }
    g_control_ready.store(true, std::memory_order_release);

    while (!g_stopping.load(std::memory_order_acquire)) {
        const int client = ::accept(listener, nullptr, nullptr);
        if (client < 0) {
            if (errno == EINTR) continue;
            break;
        }
#ifdef SO_NOSIGPIPE
        no_sigpipe = 1;
        (void)setsockopt(client, SOL_SOCKET, SO_NOSIGPIPE, &no_sigpipe, sizeof(no_sigpipe));
#endif
        const int flags = fcntl(client, F_GETFL, 0);
        if (flags < 0 || fcntl(client, F_SETFL, flags | O_NONBLOCK) != 0) {
            (void)::close(client);
            continue;
        }
        bool stop_after_reply = false;
        bool read_owns_client = false;
        do {
            char line[kRpcLineCapacity];
            const LineRead status = receive_line(client, line, sizeof(line));
            if (status == LineRead::Closed || status == LineRead::Error) break;
            if (status == LineRead::TooLong) {
                @autoreleasepool {
                    (void)send_json_line(client, error_response(@"request line is too long"));
                }
                break;
            }
            @autoreleasepool {
                NSData* data = [NSData dataWithBytes:line length:std::strlen(line)];
                NSError* parse_error = nil;
                id parsed = [NSJSONSerialization JSONObjectWithData:data
                    options:NSJSONReadingFragmentsAllowed error:&parse_error];
                NSDictionary* reply = nil;
                if (parsed == nil) reply = error_response(@"invalid JSON");
                else if (is_read_rpc(parsed)) {
                    read_owns_client = dispatch_read_rpc(client, parsed);
                    if (!read_owns_client) reply = error_response(@"a read request is already pending");
                } else reply = handle_request(parsed, stop_after_reply);
                if (reply != nil) (void)send_json_line(client, reply);
            }
            if (stop_after_reply) begin_stop();
        } while (false);
        if (!read_owns_client) (void)::close(client);
        if (stop_after_reply) break;
    }

    begin_stop();
    (void)pthread_join(read_thread, nullptr);
    (void)::close(listener);
    (void)unlink(g_socket_path);
    return nullptr;
}


} // namespace

extern "C" std::int32_t dos2_interpose_event(void* self, std::uint32_t event_id, void* args) {
    ObserverLease lease;
    if (!lease.active()) return dos2_native_event(self, event_id, args);
    const std::uint64_t tid = current_tid();
    EventScope scope(event_id, args, tid);
    const std::int32_t result = dos2_native_event(self, event_id, args);
    scope.finish(true, true, result);
    return result;
}

extern "C" bool dos2_interpose_load(void* self, void* smart_buffer) {
    ObserverLease lease;
    if (!lease.active()) return dos2_native_load(self, smart_buffer);
    LifecycleScope scope("Load", current_tid(), true);
    const bool result = dos2_native_load(self, smart_buffer);
    scope.finish_bool(result);
    return result;
}

extern "C" bool dos2_interpose_init_game(void* self) {
    ObserverLease lease;
    if (!lease.active()) return dos2_native_init_game(self);
    LifecycleScope scope("InitGame", current_tid(), true);
    const bool result = dos2_native_init_game(self);
    scope.finish_bool(result);
    return result;
}

extern "C" void dos2_interpose_delete_all_data(void* self, bool clear_all) {
    ObserverLease lease;
    if (!lease.active()) {
        dos2_native_delete_all_data(self, clear_all);
        return;
    }
    LifecycleScope scope("DeleteAllData", current_tid());
    dos2_native_delete_all_data(self, clear_all);
}

extern "C" void dos2_interpose_delete_osiris() {
    ObserverLease lease;
    if (!lease.active()) {
        dos2_native_delete_osiris();
        return;
    }
    LifecycleScope scope("DeleteOsirisObject", current_tid());
    dos2_native_delete_osiris();
}

// Apple Mach-O interposition records are replacement first, then the imported
// original symbol.  The installed game is x86_64; no arm64 PAC is involved.
struct InterposePair { const void* replacement; const void* original; };
__attribute__((used, section("__DATA,__interpose,interposing")))
static const InterposePair g_interpositions[] = {
    { reinterpret_cast<const void*>(&dos2_interpose_event),
      reinterpret_cast<const void*>(&dos2_native_event) },
    { reinterpret_cast<const void*>(&dos2_interpose_load),
      reinterpret_cast<const void*>(&dos2_native_load) },
    { reinterpret_cast<const void*>(&dos2_interpose_init_game),
      reinterpret_cast<const void*>(&dos2_native_init_game) },
    { reinterpret_cast<const void*>(&dos2_interpose_delete_all_data),
      reinterpret_cast<const void*>(&dos2_native_delete_all_data) },
    { reinterpret_cast<const void*>(&dos2_interpose_delete_osiris),
      reinterpret_cast<const void*>(&dos2_native_delete_osiris) },
};

// Export evidence also confirms these untouched argument signatures:
//   COsiris::RegisterDIVFunctions(TOsirisInitFunction*)
//   COsiris::GetFunctionMappings(MappingInfo**, std::uint32_t*) -> void
// Their argument manglings are _ZN7COsiris20RegisterDIVFunctionsEP19TOsirisInitFunction
// and _ZN7COsiris19GetFunctionMappingsEPP11MappingInfoPj. The Register return
// type is not encoded by its mangling, so it is deliberately not interposed.
// Registration callbacks and mapping allocation are outside this observer's scope.

__attribute__((constructor)) static void dos2_live_observer_init() {
    if (pthread_main_np() != 0) {
        g_main_thread_tid.store(current_tid(), std::memory_order_release);
    }
    for (std::size_t i = 0; i < kRingCapacity; ++i) {
        g_log_ring.slots[i].sequence.store(i, std::memory_order_relaxed);
    }

    const bool has_log_path = copy_env(g_log_path, sizeof(g_log_path), "DOS2_LIVE_LOG");
    const bool has_socket_path = copy_env(g_socket_path, sizeof(g_socket_path), "DOS2_LIVE_SOCKET");
    if (has_log_path) {
        g_logging_enabled.store(true, std::memory_order_release);
        pthread_t thread{};
        if (pthread_create(&thread, nullptr, logger_thread, nullptr) == 0) {
            (void)pthread_detach(thread);
        } else {
            g_logging_enabled.store(false, std::memory_order_release);
        }
    }
    if (has_socket_path) {
        pthread_t thread{};
        const int create_result = pthread_create(&thread, nullptr, control_thread, nullptr);
        if (create_result == 0) (void)pthread_detach(thread);
    }
    if (has_log_path || has_socket_path) {
        g_observation_enabled.store(true, std::memory_order_release);
    }
}
