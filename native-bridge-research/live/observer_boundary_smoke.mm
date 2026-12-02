#import <Foundation/Foundation.h>
#include <pthread.h>
#include <time.h>
#include <unistd.h>
#include <cstdio>
#include <sys/socket.h>
#include "live_api.h"

// Run in a separate process with an empty engine. Only the scheduling boundary
// and monotonic clock are controlled; reads use the real query adapter.
static bool replace_on_unlock = false;
static int wait_mode = 0;
static bool delay_native = false;
static bool controlled_clock = false;
static std::uint64_t clock_ns = 1000000000ull;
static int smoke_unlock(pthread_mutex_t*);
static int smoke_wait(pthread_cond_t*, pthread_mutex_t*, const timespec*);
static int smoke_clock_gettime(clockid_t, timespec*);
static bool control_fixture = false;
static bool fixture_listening = false;
static bool fixture_read_waiting = false;
static pthread_mutex_t fixture_mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t fixture_condition = PTHREAD_COND_INITIALIZER;
static int smoke_listen(int, int);
namespace dos2live {
void smoke_character_read(std::uint64_t, const char*, CharacterNativeSnapshotResult&) noexcept;
}
#define pthread_mutex_unlock smoke_unlock
#define pthread_cond_timedwait_relative_np smoke_wait
#define clock_gettime smoke_clock_gettime
#define read_character_skills smoke_character_read
#define listen smoke_listen
#include "observer.mm"
#undef pthread_mutex_unlock
#undef pthread_cond_timedwait_relative_np
#undef clock_gettime
#undef read_character_skills
#undef listen

static int smoke_clock_gettime(clockid_t clock, timespec* result) {
    if (!controlled_clock || clock != CLOCK_MONOTONIC) return ::clock_gettime(clock, result);
    result->tv_sec = static_cast<time_t>(clock_ns / 1000000000ull);
    result->tv_nsec = static_cast<long>(clock_ns % 1000000000ull);
    return 0;
}

static void signal_fixture(bool& flag) {
    pthread_mutex_lock(&fixture_mutex);
    flag = true;
    pthread_cond_broadcast(&fixture_condition);
    pthread_mutex_unlock(&fixture_mutex);
}

static int smoke_listen(int fd, int backlog) {
    const int result = ::listen(fd, backlog);
    if (result == 0 && control_fixture) signal_fixture(fixture_listening);
    return result;
}

static int smoke_unlock(pthread_mutex_t* mutex) {
    const int result = pthread_mutex_unlock(mutex);
    if (replace_on_unlock && mutex == &g_osiris_admission_mutex && g_read_complete) {
        replace_on_unlock = false;
        // Request B owns Running before the completed callback A resumes.
        g_pending_state.store(kPendingRunning);
    }
    return result;
}

static int smoke_wait(pthread_cond_t* condition, pthread_mutex_t* mutex, const timespec* wait) {
    if (wait_mode != 0) {
        const int mode = wait_mode;
        wait_mode = 0;
        if (mode == 1) clock_ns += 5000000ull;
        delay_native = mode == 2;
        run_pending_after_outer_event(42, 0);
        delay_native = false;
        return ETIMEDOUT;
    }
    if (control_fixture && condition == &g_read_condition) signal_fixture(fixture_read_waiting);
    return pthread_cond_timedwait_relative_np(condition, mutex, wait);
}

namespace dos2live {
void smoke_character_read(std::uint64_t epoch, const char* guid, CharacterNativeSnapshotResult& result) noexcept {
    if (delay_native) clock_ns += 5000000ull;
    read_character_skills(epoch, guid, result);
}
}

static bool wait_fixture(bool& flag) {
    pthread_mutex_lock(&fixture_mutex);
    const std::uint64_t deadline = monotonic_ns() + 3000000000ull;
    while (!flag) {
        const std::uint64_t now = monotonic_ns();
        if (now >= deadline) break;
        const std::uint64_t remaining = deadline - now;
        const timespec duration{static_cast<time_t>(remaining / 1000000000ull),
                                static_cast<long>(remaining % 1000000000ull)};
        if (pthread_cond_timedwait_relative_np(&fixture_condition, &fixture_mutex, &duration) != 0) break;
    }
    const bool ready = flag;
    pthread_mutex_unlock(&fixture_mutex);
    return ready;
}

static int fixture_client() {
    const int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) std::_Exit(2);
    sockaddr_un address{};
    address.sun_family = AF_UNIX;
    copy_text(address.sun_path, sizeof(address.sun_path), g_socket_path);
    const auto length = static_cast<socklen_t>(offsetof(sockaddr_un, sun_path) +
                                              std::strlen(address.sun_path) + 1);
    if (::connect(fd, reinterpret_cast<sockaddr*>(&address), length) != 0 ||
        fcntl(fd, F_SETFL, O_NONBLOCK) != 0) std::_Exit(2);
    return fd;
}

static NSDictionary* fixture_response(int fd) {
    char line[8192];
    if (receive_line(fd, line, sizeof(line)) != LineRead::Line) return nil;
    NSData* data = [NSData dataWithBytes:line length:std::strlen(line)];
    id response = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    return [response isKindOfClass:[NSDictionary class]] ? response : nil;
}

static bool control_responsiveness() {
    char directory[] = "/tmp/dos2-rpc-smoke-XXXXXX";
    if (mkdtemp(directory) == nullptr) return false;
    std::snprintf(g_socket_path, sizeof(g_socket_path), "%s/rpc.sock", directory);
    control_fixture = true;
    g_control_ready.store(false);
    g_pending_state.store(kPendingEmpty);
    pthread_t server{};
    if (pthread_create(&server, nullptr, control_thread, nullptr) != 0) std::_Exit(2);
    if (!wait_fixture(fixture_listening)) std::_Exit(2);

    const int reader = fixture_client();
    const std::uint64_t read_start = monotonic_ns();
    if (!send_json_line(reader, @{
            @"command": @"character_view", @"guid": @"ad9a3327-4456-42a7-9bf4-7ad60cc9e54f",
            @"request_id": @"waiting-read", @"expected_tid": @"42", @"expected_epoch": @"1",
            @"timeout_ms": @6000})) std::_Exit(2);
    if (!wait_fixture(fixture_read_waiting)) std::_Exit(2);

    const int status_client = fixture_client();
    if (!send_json_line(status_client, @{@"command": @"status"})) std::_Exit(2);
    NSDictionary* status = fixture_response(status_client);
    const bool status_responsive = [status[@"ok"] boolValue] && [status[@"pending"] boolValue];
    close(status_client);

    const int busy_client = fixture_client();
    if (!send_json_line(busy_client, @{
            @"command": @"inventory_view", @"guid": @"ad9a3327-4456-42a7-9bf4-7ad60cc9e54f",
            @"request_id": @"second-read", @"expected_tid": @"42", @"expected_epoch": @"1",
            @"timeout_ms": @10})) std::_Exit(2);
    NSDictionary* busy = fixture_response(busy_client);
    const bool busy_rejected = busy != nil && ![busy[@"ok"] boolValue];
    close(busy_client);

    const int stop_client = fixture_client();
    if (!send_json_line(stop_client, @{@"command": @"stop"})) std::_Exit(2);
    NSDictionary* stopped = fixture_response(stop_client);
    const bool stop_responsive = [stopped[@"ok"] boolValue];
    NSDictionary* cancelled = fixture_response(reader);
    const std::uint64_t elapsed = monotonic_ns() - read_start;
    const bool read_cancelled = stop_responsive && cancelled != nil &&
        ![cancelled[@"ok"] boolValue] && elapsed < 6000000000ull;
    close(reader);
    close(stop_client);
    pthread_join(server, nullptr);
    control_fixture = false;
    const bool socket_removed = access(g_socket_path, F_OK) != 0 && errno == ENOENT;
    const bool directory_removed = rmdir(directory) == 0;
    std::printf("{\"status_during_read\":%s,\"second_read_rejected\":%s,\"stop_during_read\":%s,\"read_cancelled_before_deadline\":%s,\"control_ms\":%.3f,\"socket_removed\":%s}\n",
        status_responsive ? "true" : "false", busy_rejected ? "true" : "false",
        stop_responsive ? "true" : "false", read_cancelled ? "true" : "false",
        elapsed / 1000000.0, socket_removed ? "true" : "false");
    return status_responsive && busy_rejected && stop_responsive && read_cancelled &&
        socket_removed && directory_removed;
}

static bool player_sample_deadline() {
    controlled_clock = true;
    clock_ns = 1000000000ull;
    g_pending_state.store(kPendingEmpty);
    bool stop = false;
    NSDictionary* accepted = handle_request(@{
        @"command": @"player_sample", @"request_id": @"transient-thread",
        @"expected_tid": @"42", @"expected_epoch": @"1", @"timeout_ms": @1
    }, stop);
    clock_ns += 2000000ull;
    run_pending_after_outer_event(43, 0);
    const bool released = [accepted[@"accepted"] boolValue] &&
        g_pending_state.load() == kPendingEmpty;
    NSDictionary* next = handle_request(@{
        @"command": @"player_sample", @"request_id": @"current-thread",
        @"expected_tid": @"43", @"expected_epoch": @"1", @"timeout_ms": @1000
    }, stop);
    const bool usable = released && [next[@"accepted"] boolValue];
    g_pending_state.store(kPendingEmpty);
    controlled_clock = false;
    std::printf("{\"expired_player_sample_released\":%s,\"next_player_sample_accepted\":%s}\n",
        released ? "true" : "false", usable ? "true" : "false");
    return usable;
}

static void reset_monitor_fixture(std::uint64_t tid, std::uint64_t monitor_epoch,
                                  std::uint64_t epoch) {
    g_pending_state.store(kPendingEmpty);
    g_active_lifecycles.store(0);
    g_epoch.store(epoch);
    g_monitor_tid.store(tid);
    g_monitor_candidate_tid.store(0);
    g_monitor_candidate_skips.store(0);
    g_monitor_epoch.store(monitor_epoch);
    g_monitor_last_sample_ns.store(monotonic_ns());
    g_monitor_interval_ms.store(250);
    g_monitor_dirty.store(false);
    g_monitor_priority_dirty.store(false);
    g_monitor_follow_reloads.store(true);
    g_monitor_enabled.store(true);
}

// The monitor samples on the Event thread it was started on. These checks pin
// the repair paths that keep it alive when dispatch moves to another thread.
static bool monitor_rebind_fixture() {
    reset_monitor_fixture(100, 1, 1);
    const std::uint64_t samples = g_monitor_sample_count.load();
    bool skipped_without_sampling = true;
    for (std::uint32_t i = 0; i < kMonitorRebindSkips - 1; ++i) {
        run_pending_after_outer_event(200, 0);
        skipped_without_sampling = skipped_without_sampling &&
            g_monitor_sample_count.load() == samples && g_monitor_tid.load() == 100;
    }
    run_pending_after_outer_event(200, 0);
    const bool rebound_after_skips = g_monitor_tid.load() == 200 &&
        g_monitor_sample_count.load() == samples + 1 &&
        load_player_snapshot().tid == 200;

    reset_monitor_fixture(100, 1, 2);
    const std::uint64_t epoch_samples = g_monitor_sample_count.load();
    run_pending_after_outer_event(300, 0);
    const PlayerSnapshot snapshot = load_player_snapshot();
    const bool rebound_on_epoch = g_monitor_tid.load() == 300 &&
        g_monitor_sample_count.load() == epoch_samples + 1 &&
        snapshot.tid == 300 && snapshot.epoch == 2;

    reset_monitor_fixture(100, 2, 2);
    g_last_event_tid.store(400);
    bool stop_after_reply = false;
    NSDictionary* reply = handle_request(@{@"command": @"monitor_refresh"}, stop_after_reply);
    const bool refreshed = [reply[@"ok"] boolValue] &&
        std::strcmp([reply[@"tid"] UTF8String], "400") == 0 &&
        g_monitor_tid.load() == 400 && g_monitor_dirty.load();
    g_monitor_enabled.store(false);
    NSDictionary* rejected = handle_request(@{@"command": @"monitor_refresh"}, stop_after_reply);
    const bool rejected_when_stopped = ![rejected[@"ok"] boolValue];
    g_monitor_tid.store(0);
    g_monitor_epoch.store(0);
    g_monitor_enabled.store(false);
    g_epoch.store(1);
    g_pending_state.store(kPendingEmpty);
    return skipped_without_sampling && rebound_after_skips && rebound_on_epoch &&
        refreshed && rejected_when_stopped;
}

static bool party_watch_fixture() {
    // The party GUID list and the candidate pool come from the save; the observer
    // only stores them and probes the pool for nearby characters.
    bool stop_after_reply = false;
    const char* guid = "ad9a3327-4456-42a7-9bf4-7ad60cc9e54f";
    const char* near = "11111111-1111-1111-1111-111111111111";
    NSDictionary* accepted = handle_request(@{@"command": @"party_watch",
        @"guids": @[@(guid)], @"candidates": @[@(near), @(near)]},
        stop_after_reply);
    const bool watched = [accepted[@"ok"] boolValue] &&
        [accepted[@"count"] intValue] == 1 && g_party_watch_count == 1 &&
        std::strcmp(g_party_watch_guids[0], guid) == 0 &&
        [accepted[@"candidates"] intValue] == 1 &&  // duplicates collapse
        g_party_candidate_count == 1 && g_nearby_count == 0 &&
        std::strcmp(g_party_candidates[0], near) == 0;
    NSDictionary* bad = handle_request(@{@"command": @"party_watch",
        @"guids": @[@"not-a-guid"]}, stop_after_reply);
    const bool rejected_bad = ![bad[@"ok"] boolValue];
    NSDictionary* missing = handle_request(@{@"command": @"party_watch"}, stop_after_reply);
    const bool rejected_missing = ![missing[@"ok"] boolValue];
    NSMutableArray* too_many = [NSMutableArray arrayWithCapacity:257];
    for (int i = 0; i < 257; ++i) {
        [too_many addObject:[NSString stringWithFormat:@"%08d-0000-0000-0000-000000000000", i]];
    }
    NSDictionary* overflow = handle_request(@{@"command": @"party_watch",
        @"guids": @[], @"candidates": too_many}, stop_after_reply);
    const bool rejected_overflow = ![overflow[@"ok"] boolValue];
    // The current campaign's save supplies 192 world characters; the whole pool
    // must fit so distance probes can find the ones inside 30 m.
    NSMutableArray* full_pool = [NSMutableArray arrayWithCapacity:192];
    for (int i = 0; i < 192; ++i) {
        [full_pool addObject:[NSString stringWithFormat:@"%08d-0000-0000-0000-000000000000", i]];
    }
    NSDictionary* pooled = handle_request(@{@"command": @"party_watch",
        @"guids": @[], @"candidates": full_pool}, stop_after_reply);
    const bool accepted_full_pool = [pooled[@"ok"] boolValue] &&
        [pooled[@"candidates"] intValue] == 192 && g_party_candidate_count == 192;
    (void)handle_request(@{@"command": @"party_watch",
        @"guids": @[@(guid)], @"candidates": @[@(near)]}, stop_after_reply);
    const NSDictionary* status = status_response();
    const bool status_shape = [status[@"characters"] isKindOfClass:[NSArray class]] &&
        [status[@"characters_sequence"] isKindOfClass:[NSString class]] &&
        [status[@"characters_epoch"] isKindOfClass:[NSString class]] &&
        [status[@"characters_tid"] isKindOfClass:[NSString class]] &&
        [status[@"characters_candidates"] intValue] == 1 &&
        [status[@"characters_nearby"] intValue] == 0 &&
        [status[@"characters_scanned"] isKindOfClass:[NSString class]] &&
        status[@"characters_age_ms"] == [NSNull null];
    // A party-only seed must leave the ranked pool and its scan cursor alone; an
    // explicit empty list still clears the pool.
    const std::uint32_t cursor_before = g_party_candidate_cursor;
    NSDictionary* seeded = handle_request(@{@"command": @"party_watch",
        @"guids": @[@(guid), @"22222222-2222-2222-2222-222222222222"]}, stop_after_reply);
    const bool kept_pool = [seeded[@"ok"] boolValue] &&
        [seeded[@"count"] intValue] == 2 &&
        [seeded[@"candidates"] intValue] == 1 &&
        ![seeded[@"candidates_replaced"] boolValue] &&
        g_party_watch_count == 2 && g_party_candidate_count == 1 &&
        g_party_candidate_cursor == cursor_before &&
        std::strcmp(g_party_candidates[0], near) == 0;
    NSDictionary* cleared = handle_request(@{@"command": @"party_watch",
        @"guids": @[@(guid)], @"candidates": @[]}, stop_after_reply);
    const bool cleared_pool = [cleared[@"ok"] boolValue] &&
        [cleared[@"candidates"] intValue] == 0 &&
        [cleared[@"candidates_replaced"] boolValue] &&
        g_party_candidate_count == 0 && g_nearby_count == 0;
    return watched && rejected_bad && rejected_missing && rejected_overflow &&
        accepted_full_pool && status_shape && kept_pool && cleared_pool;
}

int main() {
    @autoreleasepool {
        g_observation_enabled.store(true);
        g_control_ready.store(true);
        g_log_ready.store(true);
        g_epoch.store(1);
        const bool monitor_rebind = monitor_rebind_fixture();
        const bool sample_deadline = player_sample_deadline();
        g_pending_request = {};
        g_pending_request.kind = PendingKind::CharacterRead;
        g_pending_request.expected_tid = 42;
        g_pending_request.expected_epoch = 1;
        g_pending_state.store(kPendingReady);
        g_read_complete = false;
        replace_on_unlock = true;
        run_pending_after_outer_event(42, 0);
        const bool preserved = g_pending_state.load() == kPendingRunning;

        bool expired_rejected = false, late_rejected = false;
        controlled_clock = true;
        for (int mode = 1; mode <= 2; ++mode) {
            g_pending_state.store(kPendingEmpty);
            g_read_complete = false;
            g_read_sampled_ns = 0;
            wait_mode = mode;
            NSDictionary* reply = handle_read_batch(@{
                @"command": @"character_view", @"guid": @"ad9a3327-4456-42a7-9bf4-7ad60cc9e54f",
                @"request_id": @"deadline-check", @"expected_tid": @"42", @"expected_epoch": @"1",
                @"timeout_ms": @1
            }, monotonic_ns());
            const bool rejected = ![reply[@"ok"] boolValue];
            if (mode == 1) expired_rejected = rejected && g_read_sampled_ns == 0;
            else late_rejected = rejected && g_read_sampled_ns != 0;
        }
        controlled_clock = false;

        int sockets[2];
        if (socketpair(AF_UNIX, SOCK_STREAM, 0, sockets) != 0) return 2;
        if (fcntl(sockets[0], F_SETFL, O_NONBLOCK) != 0) return 2;
        const char request[] = "{\"command\":\"status\"}\r\nignored\n";
        if (send(sockets[1], request, sizeof(request) - 1, 0) != sizeof(request) - 1) return 2;
        char line[128];
        const bool framing = receive_line(sockets[0], line, sizeof(line)) == LineRead::Line &&
            std::strcmp(line, "{\"command\":\"status\"}") == 0;
        const char invalid[] = {'{', '\0', '}', '\n'};
        if (send(sockets[1], invalid, sizeof(invalid), 0) != sizeof(invalid)) return 2;
        const bool nul_rejected = receive_line(sockets[0], line, sizeof(line)) == LineRead::Error;
        const auto idle_start = monotonic_ns();
        const bool idle_rejected = receive_line(sockets[0], line, sizeof(line)) == LineRead::Error;
        const auto idle_elapsed = monotonic_ns() - idle_start;
        const bool idle_waited = idle_elapsed >= kRpcTransportTimeoutNs;
        int small_buffer = 1024;
        if (setsockopt(sockets[0], SOL_SOCKET, SO_SNDBUF, &small_buffer, sizeof(small_buffer)) != 0) return 2;
        static const char payload[32768]{};
        const auto send_start = monotonic_ns();
        const bool stalled_send_rejected = !send_all(sockets[0], payload, sizeof(payload), send_start + 20000000ull);
        const double send_ms = (monotonic_ns() - send_start) / 1000000.0;
        close(sockets[0]);
        close(sockets[1]);

        std::printf("{\"crlf_single_request_framing\":%s,\"nul_rejected\":%s,\"idle_receive_rejected\":%s,\"idle_ms\":%.3f,\"stalled_send_rejected\":%s,\"send_ms\":%.3f}\n",
            framing ? "true" : "false", nul_rejected ? "true" : "false",
            idle_rejected && idle_waited ? "true" : "false", idle_elapsed / 1000000.0,
            stalled_send_rejected ? "true" : "false", send_ms);
        std::printf("{\"replacement_request_preserved\":%s,\"expired_dispatch_rejected\":%s,\"late_completion_rejected\":%s}\n",
            preserved ? "true" : "false", expired_rejected ? "true" : "false", late_rejected ? "true" : "false");
        std::printf("{\"monitor_rebind\":%s}\n", monitor_rebind ? "true" : "false");
        const bool party_watch = party_watch_fixture();
        std::printf("{\"party_watch\":%s}\n", party_watch ? "true" : "false");
        const bool control_responsive = control_responsiveness();
        return monitor_rebind && party_watch && sample_deadline && preserved && expired_rejected &&
            late_rejected && framing && nul_rejected && idle_rejected && idle_waited &&
            stalled_send_rejected && control_responsive ? 0 : 1;
    }
}
