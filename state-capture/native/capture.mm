#import <Cocoa/Cocoa.h>
#import <dispatch/dispatch.h>

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <poll.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#include <atomic>
#include <memory>
#include <mutex>
#include <string>
#include <utility>
#include <unordered_map>
#include <vector>

namespace {


thread_local unsigned g_bypass = 0;
struct BypassGuard {
    BypassGuard() { ++g_bypass; }
    ~BypassGuard() { --g_bypass; }
};


std::mutex g_registryMutex;
std::unordered_map<int, std::shared_ptr<struct CaptureRecord>> g_fdRecords;
std::unordered_map<FILE*, std::shared_ptr<struct CaptureRecord>> g_streamRecords;
std::mutex g_stateMutex;
std::mutex g_eventMutex;
std::atomic<uint64_t> g_completedCaptures{0};
std::string g_captureError;
std::string g_rootPath;
std::string g_outputPath;
std::string g_capturesPath;
std::string g_eventsPath;
std::string g_socketPath;
std::atomic<bool> g_captureConfigured{false};
std::atomic<bool> g_ipcReady{false};
std::atomic<uint64_t> g_captureSequence{0};
std::atomic<uint64_t> g_requestSequence{0};
std::atomic<bool> g_stopping{false};
std::mutex g_connectionMutex;
int g_listenerFd = -1;
int g_clientFd = -1;
pthread_t g_ipcThread{};
bool g_threadStarted = false;

struct PendingRequest {
    std::string id;
    uint64_t expiresNs = 0;
};
PendingRequest g_pendingRequest;

uint64_t nowNs() {
    timespec ts{};
    if (clock_gettime(CLOCK_REALTIME, &ts) != 0) return 0;
    return static_cast<uint64_t>(ts.tv_sec) * 1000000000ull +
           static_cast<uint64_t>(ts.tv_nsec);
}

std::string jsonQuote(const std::string& value) {
    static const char hex[] = "0123456789abcdef";
    std::string out;
    out.reserve(value.size() + 2);
    out.push_back('"');
    for (unsigned char ch : value) {
        switch (ch) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (ch < 0x20) {
                    out += "\\u00";
                    out.push_back(hex[(ch >> 4) & 0xf]);
                    out.push_back(hex[ch & 0xf]);
                } else {
                    out.push_back(static_cast<char>(ch));
                }
        }
    }
    out.push_back('"');
    return out;
}

std::string jsonNullable(const std::string& value, bool present) {
    return present ? jsonQuote(value) : "null";
}

void setCaptureError(const std::string& value) {
    std::lock_guard<std::mutex> lock(g_stateMutex);
    g_captureError = value;
}

bool writeAll(int fd, const char* bytes, size_t length) {
    auto realWrite = &::write;
    size_t done = 0;
    while (done < length) {
        const ssize_t amount = realWrite(fd, bytes + done, length - done);
        if (amount < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (amount == 0) return false;
        done += static_cast<size_t>(amount);
    }
    return true;
}

bool appendEvent(const std::string& json) {
    bool okay = false;
    {
        std::lock_guard<std::mutex> eventLock(g_eventMutex);
        if (!g_eventsPath.empty()) {
            const int savedErrno = errno;
            int fd = -1;
            {
                BypassGuard guard;
                int flags = O_WRONLY | O_CREAT | O_APPEND;
#ifdef O_CLOEXEC
                flags |= O_CLOEXEC;
#endif
                fd = ::open(g_eventsPath.c_str(), flags, 0600);
            }
            if (fd >= 0) {
                {
                    BypassGuard guard;
                    okay = writeAll(fd, json.data(), json.size()) && writeAll(fd, "\n", 1);
                    if (::close(fd) != 0) okay = false;
                }
            }
            errno = savedErrno;
        }
    }
    if (!okay) setCaptureError("events_write_failed");
    return okay;
}

struct CaptureRecord {
    std::mutex mutex;
    int sourceFd = -1;
    int captureFd = -1;
    FILE* stream = nullptr;
    bool append = false;
    bool failed = false;
    bool failurePublished = false;
    bool finalized = false;
    bool closed = false;
    std::string id;
    std::string source;
    std::string path;
    std::string kind;
    std::string requestId;
    bool hasRequestId = false;
    std::string error;
    uint64_t logicalSize = 0;
};

std::string recordEventJson(const CaptureRecord& record,
                            const char* type,
                            uint64_t bytes,
                            bool complete,
                            const char* reason,
                            bool isClosed,
                            int closeResult) {
    std::string out;
    out.reserve(record.source.size() + record.path.size() + record.id.size() + 256);
    out += "{\"event\":";
    out += jsonQuote(type);
    out += ",\"id\":" + jsonQuote(record.id);
    out += ",\"source\":" + jsonQuote(record.source);
    out += ",\"path\":" + (record.path.empty() ? "null" : jsonQuote(record.path));
    out += ",\"bytes\":" + std::to_string(bytes);
    out += ",\"kind\":" + jsonQuote(record.kind);
    out += ",\"request_id\":" + jsonNullable(record.requestId, record.hasRequestId);
    out += ",\"timestamp_ns\":" + std::to_string(nowNs());
    out += ",\"complete\":" + std::string(complete ? "true" : "false");
    if (reason) out += ",\"error\":" + jsonQuote(reason);
    if (isClosed) {
        out += ",\"closed\":true,\"close_result\":" + std::to_string(closeResult);
    }
    out.push_back('}');
    return out;
}

uint64_t captureFileSize(const CaptureRecord& record) {
    if (record.captureFd < 0) return 0;
    struct stat st{};
    if (fstat(record.captureFd, &st) != 0 || st.st_size < 0) return record.logicalSize;
    return static_cast<uint64_t>(st.st_size);
}

void markFailure(CaptureRecord& record, const char* reason) {
    if (!record.failed) {
        record.failed = true;
        record.error = reason ? reason : "capture_failed";
        setCaptureError(record.error);
    }
    if (!record.failurePublished) {
        record.failurePublished = true;
        appendEvent(recordEventJson(record, "capture_failed", captureFileSize(record), false,
                                    record.error.c_str(), false, 0));
    }
}

void finalizeCapture(CaptureRecord& record, bool sourceCloseOkay, int sourceCloseResult) {
    if (record.finalized) return;
    record.finalized = true;
    if (!sourceCloseOkay) markFailure(record, "source_close_failed");
    if (record.captureFd >= 0 && !record.failed) {
        int syncResult = -1;
        {
            BypassGuard guard;
            syncResult = fsync(record.captureFd);
        }
        if (syncResult != 0) markFailure(record, "capture_fsync_failed");
    }
    const uint64_t bytes = captureFileSize(record);
    if (record.captureFd >= 0) {
        int closeResult = -1;
        {
            BypassGuard guard;
            closeResult = ::close(record.captureFd);
        }
        if (closeResult != 0) markFailure(record, "capture_close_failed");
        record.captureFd = -1;
    }
    record.closed = true;
    const bool complete = !record.failed && sourceCloseOkay;
    if (complete) {
        if (appendEvent(recordEventJson(record, "capture_closed", bytes, true, nullptr,
                                        true, sourceCloseResult))) {
            g_completedCaptures.fetch_add(1, std::memory_order_relaxed);
        }
    } else {
        const char* reason = record.error.empty() ? "capture_incomplete" : record.error.c_str();
        appendEvent(recordEventJson(record, "capture_failed", bytes, false, reason,
                                    true, sourceCloseResult));
    }
}

void unregisterDescriptor(int fd, const std::shared_ptr<CaptureRecord>& record) {
    std::lock_guard<std::mutex> lock(g_registryMutex);
    auto it = g_fdRecords.find(fd);
    if (it != g_fdRecords.end() && it->second == record) g_fdRecords.erase(it);
}

void unregisterStream(FILE* stream, const std::shared_ptr<CaptureRecord>& record) {
    std::lock_guard<std::mutex> lock(g_registryMutex);
    auto it = g_streamRecords.find(stream);
    if (it != g_streamRecords.end() && it->second == record) g_streamRecords.erase(it);
}

std::shared_ptr<CaptureRecord> recordForDescriptor(int fd) {
    std::lock_guard<std::mutex> lock(g_registryMutex);
    auto it = g_fdRecords.find(fd);
    return it == g_fdRecords.end() ? std::shared_ptr<CaptureRecord>() : it->second;
}

std::shared_ptr<CaptureRecord> recordForStream(FILE* stream) {
    std::lock_guard<std::mutex> lock(g_registryMutex);
    auto it = g_streamRecords.find(stream);
    return it == g_streamRecords.end() ? std::shared_ptr<CaptureRecord>() : it->second;
}

void registerRecord(const std::shared_ptr<CaptureRecord>& record) {
    std::lock_guard<std::mutex> lock(g_registryMutex);
    if (record->sourceFd >= 0) g_fdRecords[record->sourceFd] = record;
    if (record->stream) g_streamRecords[record->stream] = record;
}

bool hasSaveSuffix(const std::string& path, std::string* kind) {
    const size_t slash = path.find_last_of('/');
    const size_t dot = path.find_last_of('.');
    if (dot == std::string::npos || (slash != std::string::npos && dot < slash)) return false;
    std::string suffix = path.substr(dot);
    for (char& ch : suffix) {
        if (ch >= 'A' && ch <= 'Z') ch = static_cast<char>(ch - 'A' + 'a');
    }
    if (suffix == ".lsv") {
        *kind = "lsv";
        return true;
    }
    if (suffix == ".lsf") {
        *kind = "lsf";
        return true;
    }
    return false;
}

bool pathWithinRoot(const std::string& path) {
    if (g_rootPath.empty() || path.size() < g_rootPath.size()) return false;
    if (path.compare(0, g_rootPath.size(), g_rootPath) != 0) return false;
    return path.size() == g_rootPath.size() || g_rootPath.back() == '/' || path[g_rootPath.size()] == '/';
}

bool sourcePathForFd(int fd, std::string* path, std::string* kind) {
    char raw[PATH_MAX] = {};
#ifdef F_GETPATH
    if (fcntl(fd, F_GETPATH, raw) != 0) return false;
#else
    return false;
#endif
    char resolved[PATH_MAX] = {};
    if (!realpath(raw, resolved)) return false;
    *path = resolved;
    return pathWithinRoot(*path) && hasSaveSuffix(*path, kind);
}

std::string pendingRequestId(bool* present) {
    std::lock_guard<std::mutex> lock(g_stateMutex);
    if (!g_pendingRequest.id.empty() && nowNs() <= g_pendingRequest.expiresNs) {
        *present = true;
        return g_pendingRequest.id;
    }
    *present = false;
    return std::string();
}

void publishUnsupported(const std::shared_ptr<CaptureRecord>& record, const char* reason) {
    markFailure(*record, reason);
}

bool captureOutputFile(const std::string& id, const std::string& kind,
                       std::string* fullPath, int* fdOut) {
    const std::string name = "capture-" + id + "." + kind;
    *fullPath = g_capturesPath + "/" + name;
    const int savedErrno = errno;
    int fd = -1;
    {
        BypassGuard guard;
        int flags = O_RDWR | O_CREAT | O_EXCL;
#ifdef O_CLOEXEC
        flags |= O_CLOEXEC;
#endif
        fd = ::open(fullPath->c_str(), flags, 0600);
    }
    errno = savedErrno;
    if (fd < 0) return false;
    *fdOut = fd;
    return true;
}

std::shared_ptr<CaptureRecord> makeCaptureRecord(int sourceFd,
                                                 FILE* stream,
                                                 bool append,
                                                 bool truncating) {
    std::string source;
    std::string kind;
    if (!sourcePathForFd(sourceFd, &source, &kind)) return nullptr;

    std::shared_ptr<CaptureRecord> record = std::make_shared<CaptureRecord>();
    record->sourceFd = sourceFd;
    record->stream = stream;
    record->append = append;
    record->source = source;
    record->kind = kind;
    bool hasRequest = false;
    record->requestId = pendingRequestId(&hasRequest);
    record->hasRequestId = hasRequest;
    const uint64_t sequence = g_captureSequence.fetch_add(1, std::memory_order_relaxed) + 1;
    record->id = "cap-" + std::to_string(getpid()) + "-" + std::to_string(nowNs()) + "-" + std::to_string(sequence);

    struct stat sourceStat{};
    if (fstat(sourceFd, &sourceStat) != 0 || sourceStat.st_size < 0) {
        publishUnsupported(record, "source_stat_failed");
        return record;
    }
    if (!S_ISREG(sourceStat.st_mode)) {
        publishUnsupported(record, "unsupported_source_type");
        return record;
    }
    if (!truncating && sourceStat.st_size != 0) {
        publishUnsupported(record, "unsupported_existing_prefix");
        return record;
    }
    if (sourceStat.st_size != 0) {
        publishUnsupported(record, "unsupported_nonempty_source");
        return record;
    }
    if (!captureOutputFile(record->id, kind, &record->path, &record->captureFd)) {
        publishUnsupported(record, "capture_file_open_failed");
        return record;
    }
    record->logicalSize = 0;
    return record;
}

bool mirrorAt(CaptureRecord& record, const void* bytes, size_t length, off_t offset) {
    if (record.failed || record.captureFd < 0) return false;
    if (offset < 0 || length > static_cast<uint64_t>(LLONG_MAX) ||
        static_cast<uint64_t>(offset) > static_cast<uint64_t>(LLONG_MAX) - static_cast<uint64_t>(length)) {
        markFailure(record, "invalid_capture_offset");
        return false;
    }
    size_t done = 0;
    while (done < length) {
        const ssize_t amount = pwrite(record.captureFd,
                                      static_cast<const char*>(bytes) + done,
                                      length - done,
                                      offset + static_cast<off_t>(done));
        if (amount < 0) {
            if (errno == EINTR) continue;
            markFailure(record, "capture_write_failed");
            return false;
        }
        if (amount == 0) {
            markFailure(record, "capture_short_write");
            return false;
        }
        done += static_cast<size_t>(amount);
    }
    const uint64_t end = static_cast<uint64_t>(offset) + length;
    if (end > record.logicalSize) record.logicalSize = end;
    return true;
}

void preparePendingRequest(const std::string& id) {
    std::lock_guard<std::mutex> lock(g_stateMutex);
    g_pendingRequest.id = id;
    g_pendingRequest.expiresNs = nowNs() + 120000000000ull;
}

std::string generatedRequestId() {
    const uint64_t sequence = g_requestSequence.fetch_add(1, std::memory_order_relaxed) + 1;
    return "req-" + std::to_string(getpid()) + "-" + std::to_string(nowNs()) + "-" + std::to_string(sequence);
}

bool makeDirectories(const std::string& path) {
    if (path.empty() || path[0] != '/') return false;
    std::string current;
    current.reserve(path.size());
    current.push_back('/');
    size_t start = 1;
    while (start <= path.size()) {
        const size_t end = path.find('/', start);
        const std::string part = path.substr(start, end == std::string::npos ? std::string::npos : end - start);
        if (!part.empty()) {
            if (current.size() > 1) current.push_back('/');
            current += part;
            if (pathWithinRoot(current)) return false;
            if (mkdir(current.c_str(), 0700) != 0 && errno != EEXIST) return false;
            struct stat st{};
            if (stat(current.c_str(), &st) != 0 || !S_ISDIR(st.st_mode)) return false;
            char resolved[PATH_MAX] = {};
            if (!realpath(current.c_str(), resolved) || pathWithinRoot(resolved)) return false;
        }
        if (end == std::string::npos) break;
        start = end + 1;
    }
    return true;
}

std::string lexicalAbsolutePath(const std::string& path) {
    std::vector<std::string> parts;
    size_t start = 1;
    while (start <= path.size()) {
        const size_t end = path.find('/', start);
        const std::string part = path.substr(start, end == std::string::npos ? std::string::npos : end - start);
        if (!part.empty() && part != ".") {
            if (part == "..") {
                if (!parts.empty()) parts.pop_back();
            } else {
                parts.push_back(part);
            }
        }
        if (end == std::string::npos) break;
        start = end + 1;
    }
    std::string normalized = "/";
    for (size_t i = 0; i < parts.size(); ++i) {
        if (i) normalized.push_back('/');
        normalized += parts[i];
    }
    return normalized;
}

bool initializeCapturePaths() {
    const char* rootEnv = getenv("DOS2_CAPTURE_ROOT");
    const char* outputEnv = getenv("DOS2_CAPTURE_DIR");
    const char* socketEnv = getenv("DOS2_CAPTURE_SOCKET");
    if (!socketEnv || socketEnv[0] != '/') {
        setCaptureError("capture_socket_path_missing_or_not_absolute");
        return false;
    }
    g_socketPath = socketEnv;
    if (g_socketPath.size() >= sizeof(((sockaddr_un*)nullptr)->sun_path)) {
        g_socketPath.clear();
        setCaptureError("capture_socket_path_too_long");
        return false;
    }
    if (!rootEnv || !outputEnv) {
        setCaptureError("missing_capture_environment");
        return false;
    }
    if (rootEnv[0] != '/' || outputEnv[0] != '/') {
        setCaptureError("capture_paths_must_be_absolute");
        return false;
    }
    char rootResolved[PATH_MAX] = {};
    if (!realpath(rootEnv, rootResolved)) {
        setCaptureError("capture_root_unavailable");
        return false;
    }
    g_rootPath = rootResolved;
    g_outputPath = lexicalAbsolutePath(outputEnv);
    auto isAncestor = [](const std::string& parent, const std::string& child) {
        if (child.size() < parent.size() || child.compare(0, parent.size(), parent) != 0) return false;
        return child.size() == parent.size() || parent.back() == '/' || child[parent.size()] == '/';
    };
    if (isAncestor(g_rootPath, g_outputPath) || isAncestor(g_outputPath, g_rootPath)) {
        setCaptureError("capture_output_must_be_separate_from_game_storage");
        return false;
    }
    if (!makeDirectories(g_outputPath)) {
        setCaptureError("capture_output_directory_failed");
        return false;
    }
    char outputResolved[PATH_MAX] = {};
    if (!realpath(g_outputPath.c_str(), outputResolved)) {
        setCaptureError("capture_output_resolution_failed");
        return false;
    }
    g_outputPath = outputResolved;
    if (isAncestor(g_rootPath, g_outputPath) || isAncestor(g_outputPath, g_rootPath)) {
        setCaptureError("capture_output_must_be_separate_from_game_storage");
        return false;
    }
    g_capturesPath = g_outputPath + "/captures";
    if (mkdir(g_capturesPath.c_str(), 0700) != 0 && errno != EEXIST) {
        setCaptureError("capture_directory_create_failed");
        return false;
    }
    struct stat capturesStat{};
    if (lstat(g_capturesPath.c_str(), &capturesStat) != 0 || !S_ISDIR(capturesStat.st_mode) ||
        capturesStat.st_uid != getuid()) {
        setCaptureError("capture_directory_invalid");
        return false;
    }
    char capturesResolved[PATH_MAX] = {};
    if (!realpath(g_capturesPath.c_str(), capturesResolved)) {
        setCaptureError("capture_directory_resolution_failed");
        return false;
    }
    g_capturesPath = capturesResolved;
    if (isAncestor(g_rootPath, g_capturesPath) || isAncestor(g_capturesPath, g_rootPath)) {
        setCaptureError("capture_directory_must_be_separate_from_game_storage");
        return false;
    }
    g_eventsPath = g_outputPath + "/events.jsonl";
    struct stat eventsStat{};
    if (lstat(g_eventsPath.c_str(), &eventsStat) == 0) {
        if (!S_ISREG(eventsStat.st_mode) || eventsStat.st_uid != getuid()) {
            setCaptureError("capture_event_log_invalid");
            return false;
        }
        char eventsResolved[PATH_MAX] = {};
        if (!realpath(g_eventsPath.c_str(), eventsResolved) || pathWithinRoot(eventsResolved)) {
            setCaptureError("capture_event_log_must_be_separate_from_game_storage");
            return false;
        }
    } else if (errno != ENOENT) {
        setCaptureError("capture_event_log_check_failed");
        return false;
    }
    setCaptureError("");
    g_captureConfigured.store(true, std::memory_order_release);
    return true;
}

std::string buildStatusResponse(bool appActive, bool windowReady, NSInteger windowId,
                                const std::string& windowTitle) {
    std::string error;
    {
        std::lock_guard<std::mutex> lock(g_stateMutex);
        error = g_captureError;
    }
    std::string out = "{\"ok\":true,\"pid\":" + std::to_string(getpid());
    const bool ready = g_captureConfigured.load(std::memory_order_acquire) &&
                       g_ipcReady.load(std::memory_order_acquire);
    out += ",\"ready\":" + std::string(ready ? "true" : "false");
    out += ",\"capture_error\":" + jsonNullable(error, !error.empty());
    out += ",\"app_active\":" + std::string(appActive ? "true" : "false");
    out += ",\"window_ready\":" + std::string(windowReady ? "true" : "false");
    out += ",\"window_id\":";
    out += windowReady ? std::to_string(windowId) : "null";
    out += ",\"window_title\":" + jsonNullable(windowTitle, windowReady);
    out += ",\"captures\":" + std::to_string(g_completedCaptures.load(std::memory_order_relaxed)) + "}";
    return out;
}

struct UiCommand {
    enum class Kind { Status, Quicksave, Key } kind;
    int keycode = 0;
    std::string requestId;
    pthread_mutex_t mutex;
    pthread_cond_t condition;
    bool started = false;
    bool cancelled = false;
    bool done = false;
    std::string response;

    UiCommand(Kind k, int key, std::string id)
        : kind(k), keycode(key), requestId(std::move(id)) {
        pthread_mutex_init(&mutex, nullptr);
        pthread_cond_init(&condition, nullptr);
    }
    ~UiCommand() {
        pthread_cond_destroy(&condition);
        pthread_mutex_destroy(&mutex);
    }
};

bool gameWindowReady(NSApplication* app, NSWindow** windowOut) {
    if (!app) return false;
    NSWindow* window = [app keyWindow];
    if (!window) window = [app mainWindow];
    if (!window || ![window isVisible] || [window isMiniaturized]) return false;
    if (windowOut) *windowOut = window;
    return true;
}

NSString* keyCharacters(int keycode) {
    switch (keycode) {
        case 96: return @"\uF708";
        case 36: return @"\r";
        case 53: return @"\033";
        case 123: return @"\uF702";
        case 124: return @"\uF703";
        case 125: return @"\uF701";
        case 126: return @"\uF700";
        default: return @"";
    }
}

bool postKeyToOwnApp(NSApplication* app, NSWindow* window, int keycode) {
    if (!app || !window) return false;
    NSString* chars = keyCharacters(keycode);
    const NSEventModifierFlags modifiers = keycode == 96 || (keycode >= 123 && keycode <= 126)
        ? NSEventModifierFlagFunction : 0;
    const NSTimeInterval stamp = [[NSProcessInfo processInfo] systemUptime];
    NSEvent* down = [NSEvent keyEventWithType:NSEventTypeKeyDown
                                     location:NSZeroPoint
                                modifierFlags:modifiers
                                    timestamp:stamp
                                 windowNumber:[window windowNumber]
                                      context:nil
                                   characters:chars
                  charactersIgnoringModifiers:chars
                                    isARepeat:NO
                                      keyCode:static_cast<unsigned short>(keycode)];
    NSEvent* up = [NSEvent keyEventWithType:NSEventTypeKeyUp
                                   location:NSZeroPoint
                              modifierFlags:modifiers
                                  timestamp:stamp
                               windowNumber:[window windowNumber]
                                    context:nil
                                 characters:chars
                charactersIgnoringModifiers:chars
                                  isARepeat:NO
                                    keyCode:static_cast<unsigned short>(keycode)];
    if (!down || !up) return false;
    [app postEvent:down atStart:NO];
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 80 * NSEC_PER_MSEC), dispatch_get_main_queue(), ^{
        [app postEvent:up atStart:NO];
    });
    return true;
}

void completeUiCommand(const std::shared_ptr<UiCommand>& command) {
    pthread_mutex_lock(&command->mutex);
    if (command->cancelled) {
        command->done = true;
        pthread_cond_signal(&command->condition);
        pthread_mutex_unlock(&command->mutex);
        return;
    }
    command->started = true;
    pthread_mutex_unlock(&command->mutex);

    @autoreleasepool {
        NSApplication* app = NSApp;
        const bool appActive = app && [app isActive];
        NSWindow* window = nil;
        const bool windowReady = gameWindowReady(app, &window);
        if (command->kind == UiCommand::Kind::Status) {
            const NSInteger windowId = windowReady ? [window windowNumber] : -1;
            const char* titleUtf8 = windowReady ? [[window title] UTF8String] : nullptr;
            const std::string windowTitle = titleUtf8 ? titleUtf8 : "";
            command->response = buildStatusResponse(appActive, windowReady, windowId, windowTitle);
        } else if (!app || !windowReady) {
            command->response = "{\"ok\":false,\"error\":\"ui_not_ready\"}";
        } else if (!appActive) {
            command->response = "{\"ok\":false,\"error\":\"not_active\"}";
        } else if (command->kind == UiCommand::Kind::Quicksave) {
            if (postKeyToOwnApp(app, window, 96)) {
                preparePendingRequest(command->requestId);
                command->response = "{\"ok\":true,\"accepted\":true,\"request_id\":" +
                                    jsonQuote(command->requestId) + "}";
            } else {
                command->response = "{\"ok\":false,\"error\":\"key_event_failed\"}";
            }
        } else if (!postKeyToOwnApp(app, window, command->keycode)) {
            command->response = "{\"ok\":false,\"error\":\"key_event_failed\"}";
        } else {
            command->response = "{\"ok\":true,\"accepted\":true}";
        }
    }

    pthread_mutex_lock(&command->mutex);
    command->done = true;
    pthread_cond_signal(&command->condition);
    pthread_mutex_unlock(&command->mutex);
}

void uiCommandCallback(void* context) {
    std::shared_ptr<UiCommand>* holder = static_cast<std::shared_ptr<UiCommand>*>(context);
    std::shared_ptr<UiCommand> command = *holder;
    delete holder;
    completeUiCommand(command);
}

std::string runUiCommand(UiCommand::Kind kind, int keycode, const std::string& requestId) {
    std::shared_ptr<UiCommand> command = std::make_shared<UiCommand>(kind, keycode, requestId);
    std::shared_ptr<UiCommand>* holder = new std::shared_ptr<UiCommand>(command);
    dispatch_async_f(dispatch_get_main_queue(), holder, uiCommandCallback);

    timespec deadline{};
    clock_gettime(CLOCK_REALTIME, &deadline);
    deadline.tv_sec += 2;
    pthread_mutex_lock(&command->mutex);
    int waitResult = 0;
    while (!command->done && waitResult == 0) {
        waitResult = pthread_cond_timedwait(&command->condition, &command->mutex, &deadline);
    }
    if (!command->done && !command->started) {
        command->cancelled = true;
        pthread_mutex_unlock(&command->mutex);
        if (kind == UiCommand::Kind::Status) return buildStatusResponse(false, false, -1, std::string());
        return "{\"ok\":false,\"error\":\"ui_not_ready\"}";
    }
    while (!command->done) pthread_cond_wait(&command->condition, &command->mutex);
    const std::string response = command->response;
    pthread_mutex_unlock(&command->mutex);
    return response;
}

std::string jsonStringValue(NSDictionary* object, NSString* key, bool* valid) {
    id value = [object objectForKey:key];
    if (!value || value == [NSNull null]) {
        *valid = true;
        return std::string();
    }
    if (![value isKindOfClass:[NSString class]]) {
        *valid = false;
        return std::string();
    }
    const char* utf8 = [(NSString*)value UTF8String];
    if (!utf8) {
        *valid = false;
        return std::string();
    }
    *valid = true;
    return std::string(utf8);
}

std::string handleRequest(const char* bytes, size_t length) {
    @autoreleasepool {
        NSData* data = [NSData dataWithBytes:bytes length:length];
        NSError* error = nil;
        id parsed = [NSJSONSerialization JSONObjectWithData:data
                                                    options:NSJSONReadingFragmentsAllowed
                                                      error:&error];
        if (error || ![parsed isKindOfClass:[NSDictionary class]])
            return "{\"ok\":false,\"error\":\"invalid_json\"}";
        NSDictionary* object = (NSDictionary*)parsed;
        bool commandValid = false;
        const std::string command = jsonStringValue(object, @"command", &commandValid);
        if (!commandValid || command.empty())
            return "{\"ok\":false,\"error\":\"invalid_command\"}";
        if (command == "status") return runUiCommand(UiCommand::Kind::Status, 0, std::string());
        if (command == "quicksave") {
            bool idValid = false;
            std::string requestId = jsonStringValue(object, @"request_id", &idValid);
            if (!idValid || requestId.size() > 256)
                return "{\"ok\":false,\"error\":\"invalid_request_id\"}";
            if (requestId.empty()) requestId = generatedRequestId();
            return runUiCommand(UiCommand::Kind::Quicksave, 96, requestId);
        }
        if (command == "key") {
            id keyObject = [object objectForKey:@"keycode"];
            if (![keyObject isKindOfClass:[NSNumber class]])
                return "{\"ok\":false,\"error\":\"invalid_keycode\"}";
            NSNumber* number = (NSNumber*)keyObject;
            const double numeric = [number doubleValue];
            const int keycode = [number intValue];
            if (numeric != static_cast<double>(keycode) ||
                !(keycode == 36 || keycode == 53 || (keycode >= 123 && keycode <= 126)))
                return "{\"ok\":false,\"error\":\"invalid_keycode\"}";
            return runUiCommand(UiCommand::Kind::Key, keycode, std::string());
        }
        return "{\"ok\":false,\"error\":\"unsupported_command\"}";
    }
}

void serveClient(int clientFd) {
    timeval timeout{};
    timeout.tv_sec = 3;
    setsockopt(clientFd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
#ifdef SO_NOSIGPIPE
    int yes = 1;
    setsockopt(clientFd, SOL_SOCKET, SO_NOSIGPIPE, &yes, sizeof(yes));
#endif
    uid_t peerUid = static_cast<uid_t>(-1);
    gid_t peerGid = static_cast<gid_t>(-1);
    if (getpeereid(clientFd, &peerUid, &peerGid) != 0 || peerUid != getuid()) {
        const char denied[] = "{\"ok\":false,\"error\":\"same_uid_required\"}\n";
        send(clientFd, denied, sizeof(denied) - 1, 0);
        return;
    }

    std::string request;
    request.reserve(1024);
    char buffer[1024];
    bool receivedLine = false;
    while (request.size() < 8192) {
        const ssize_t amount = recv(clientFd, buffer, sizeof(buffer), 0);
        if (amount < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (amount == 0) break;
        for (ssize_t i = 0; i < amount; ++i) {
            if (buffer[i] == '\n') {
                receivedLine = true;
                break;
            }
            request.push_back(buffer[i]);
            if (request.size() >= 8192) break;
        }
        if (receivedLine) break;
    }
    std::string response = receivedLine ? handleRequest(request.data(), request.size())
                                        : "{\"ok\":false,\"error\":\"request_too_large_or_incomplete\"}";
    response.push_back('\n');
    size_t sent = 0;
    while (sent < response.size()) {
        const ssize_t amount = send(clientFd, response.data() + sent, response.size() - sent, 0);
        if (amount < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (amount == 0) break;
        sent += static_cast<size_t>(amount);
    }
}

void* ipcThread(void*) {
    if (g_stopping.load(std::memory_order_acquire)) return nullptr;
    const bool pathsOkay = initializeCapturePaths();
    int listener = -1;
    if (!g_socketPath.empty()) {
        sockaddr_un address{};
        address.sun_family = AF_UNIX;
        const socklen_t addressLength = static_cast<socklen_t>(offsetof(sockaddr_un, sun_path) +
                                                               g_socketPath.size());
        address.sun_len = static_cast<decltype(address.sun_len)>(addressLength);
        memcpy(address.sun_path, g_socketPath.c_str(), g_socketPath.size() + 1);
        const int savedErrno = errno;
        {
            BypassGuard guard;
            listener = socket(AF_UNIX, SOCK_STREAM, 0);
        }
        if (listener >= 0) {
            struct stat existing{};
            if (lstat(g_socketPath.c_str(), &existing) == 0) {
                setCaptureError("capture_socket_path_in_use");
                close(listener);
                listener = -1;
            } else if (errno != ENOENT) {
                setCaptureError("capture_socket_path_check_failed");
                close(listener);
                listener = -1;
            } else {
                const int bindResult = bind(listener, reinterpret_cast<sockaddr*>(&address), addressLength);
                const bool bound = bindResult == 0;
                if (!bound || chmod(g_socketPath.c_str(), 0600) != 0 || listen(listener, 8) != 0 ||
                    fcntl(listener, F_SETFL, O_NONBLOCK) != 0 || fcntl(listener, F_SETFD, FD_CLOEXEC) != 0) {
                    setCaptureError("capture_socket_setup_failed");
                    close(listener);
                    listener = -1;
                    if (bound) unlink(g_socketPath.c_str());
                }
            }
        } else {
            setCaptureError("capture_socket_create_failed");
        }
        errno = savedErrno;
    }

    if (listener >= 0) {
        {
            std::lock_guard<std::mutex> lock(g_connectionMutex);
            g_listenerFd = listener;
        }
        g_ipcReady.store(true, std::memory_order_release);
        if (pathsOkay && g_captureConfigured.load(std::memory_order_acquire)) {
            std::string ready = "{\"event\":\"ready\",\"pid\":" + std::to_string(getpid()) +
                                ",\"timestamp_ns\":" + std::to_string(nowNs()) + "}";
            appendEvent(ready);
        }
        while (!g_stopping.load(std::memory_order_acquire)) {
            pollfd readiness{listener, POLLIN, 0};
            const int available = poll(&readiness, 1, 100);
            if (available == 0) continue;
            if (available < 0) {
                if (errno == EINTR) continue;
                break;
            }
            if (!(readiness.revents & POLLIN)) break;
            int client = accept(listener, nullptr, nullptr);
            if (client < 0) {
                if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) continue;
                break;
            }
            if (fcntl(client, F_SETFL, 0) != 0 || fcntl(client, F_SETFD, FD_CLOEXEC) != 0) {
                close(client);
                continue;
            }
            {
                std::lock_guard<std::mutex> lock(g_connectionMutex);
                g_clientFd = client;
            }
            if (!g_stopping.load(std::memory_order_acquire)) serveClient(client);
            {
                std::lock_guard<std::mutex> lock(g_connectionMutex);
                g_clientFd = -1;
                close(client);
            }
        }
        {
            std::lock_guard<std::mutex> lock(g_connectionMutex);
            g_listenerFd = -1;
            close(listener);
        }
        unlink(g_socketPath.c_str());
    }
    g_captureConfigured.store(false, std::memory_order_release);
    g_ipcReady.store(false, std::memory_order_release);
    return nullptr;
}

struct CaptureLifetime {
    CaptureLifetime() {
        const int result = pthread_create(&g_ipcThread, nullptr, ipcThread, nullptr);
        if (result != 0) setCaptureError("capture_thread_create_failed");
        else g_threadStarted = true;
    }
    ~CaptureLifetime() {
        g_captureConfigured.store(false, std::memory_order_release);
        g_ipcReady.store(false, std::memory_order_release);
        g_stopping.store(true, std::memory_order_release);
        {
            std::lock_guard<std::mutex> lock(g_connectionMutex);
            if (g_listenerFd >= 0) shutdown(g_listenerFd, SHUT_RDWR);
            if (g_clientFd >= 0) shutdown(g_clientFd, SHUT_RDWR);
        }
        if (g_threadStarted) pthread_join(g_ipcThread, nullptr);
    }
};
CaptureLifetime g_captureLifetime;

int interposed_open(const char* path, int flags, ...) {
    mode_t mode = 0;
    if (flags & O_CREAT) {
        va_list args;
        va_start(args, flags);
        mode = static_cast<mode_t>(va_arg(args, int));
        va_end(args);
    }
    // libSystem may call us before TLS and C++ runtime initialization.
    if (!g_captureConfigured.load(std::memory_order_acquire))
        return (flags & O_CREAT) ? ::open(path, flags, mode) : ::open(path, flags);
    const int entryErrno = errno;
    auto realOpen = &::open;
    errno = entryErrno;
    if (g_bypass) return (flags & O_CREAT) ? realOpen(path, flags, mode) : realOpen(path, flags);
    int fd;
    {
        BypassGuard guard;
        fd = (flags & O_CREAT) ? realOpen(path, flags, mode) : realOpen(path, flags);
    }
    const int operationErrno = errno;
    if (fd >= 0 && g_captureConfigured.load(std::memory_order_acquire)) {
        const bool canWrite = (flags & O_ACCMODE) != O_RDONLY;
        if (canWrite) {
            const bool append = (flags & O_APPEND) != 0;
            const bool truncating = (flags & O_TRUNC) != 0;
            auto record = makeCaptureRecord(fd, nullptr, append, truncating);
            if (record) registerRecord(record);
        }
    }
    errno = operationErrno;
    return fd;
}

int interposed_openat(int dirfd, const char* path, int flags, ...) {
    mode_t mode = 0;
    if (flags & O_CREAT) {
        va_list args;
        va_start(args, flags);
        mode = static_cast<mode_t>(va_arg(args, int));
        va_end(args);
    }
    if (!g_captureConfigured.load(std::memory_order_acquire))
        return (flags & O_CREAT) ? ::openat(dirfd, path, flags, mode) : ::openat(dirfd, path, flags);
    const int entryErrno = errno;
    auto realOpenAt = &::openat;
    errno = entryErrno;
    if (g_bypass) return (flags & O_CREAT) ? realOpenAt(dirfd, path, flags, mode) : realOpenAt(dirfd, path, flags);
    int fd;
    {
        BypassGuard guard;
        fd = (flags & O_CREAT) ? realOpenAt(dirfd, path, flags, mode) : realOpenAt(dirfd, path, flags);
    }
    const int operationErrno = errno;
    if (fd >= 0 && g_captureConfigured.load(std::memory_order_acquire) &&
        (flags & O_ACCMODE) != O_RDONLY) {
        auto record = makeCaptureRecord(fd, nullptr, (flags & O_APPEND) != 0,
                                        (flags & O_TRUNC) != 0);
        if (record) registerRecord(record);
    }
    errno = operationErrno;
    return fd;
}

FILE* interposed_fopen(const char* path, const char* mode) {
    if (!g_captureConfigured.load(std::memory_order_acquire)) return ::fopen(path, mode);
    const int entryErrno = errno;
    auto realFopen = &::fopen;
    errno = entryErrno;
    FILE* stream;
    {
        BypassGuard guard;
        stream = realFopen(path, mode);
    }
    const int operationErrno = errno;
    if (stream && mode && g_captureConfigured.load(std::memory_order_acquire)) {
        const bool truncating = strchr(mode, 'w') != nullptr;
        const bool append = strchr(mode, 'a') != nullptr;
        const bool canWrite = truncating || append || strchr(mode, '+') != nullptr;
        if (canWrite) {
            const int fd = fileno(stream);
            auto record = makeCaptureRecord(fd, stream, append, truncating);
            if (record) registerRecord(record);
        }
    }
    errno = operationErrno;
    return stream;
}

size_t interposed_fwrite(const void* bytes, size_t size, size_t count, FILE* stream) {
    if (!g_captureConfigured.load(std::memory_order_acquire)) return ::fwrite(bytes, size, count, stream);
    const int entryErrno = errno;
    auto realFwrite = &::fwrite;
    errno = entryErrno;
    if (g_bypass || !g_captureConfigured.load(std::memory_order_acquire)) return realFwrite(bytes, size, count, stream);
    auto record = recordForStream(stream);
    if (!record) {
        BypassGuard guard;
        return realFwrite(bytes, size, count, stream);
    }
    std::unique_lock<std::mutex> lock(record->mutex);
    if (record->closed || record->failed || record->captureFd < 0) {
        BypassGuard guard;
        errno = entryErrno;
        return realFwrite(bytes, size, count, stream);
    }
    auto realFtell = &::ftell;
    long before = -1;
    long after = -1;
    int operationErrno = entryErrno;
    size_t written = 0;
    {
        BypassGuard guard;
        before = realFtell(stream);
        errno = entryErrno;
        written = realFwrite(bytes, size, count, stream);
        operationErrno = errno;
        if (written && record->append) {
            errno = operationErrno;
            after = realFtell(stream);
            errno = operationErrno;
        }
    }
    if (written && size) {
        if (written > SIZE_MAX / size) {
            markFailure(*record, "stdio_write_size_overflow");
        } else {
            const size_t byteCount = written * size;
            off_t offset = -1;
            if (record->append) {
                if (after >= 0 && byteCount <= static_cast<size_t>(LONG_MAX) &&
                    static_cast<uint64_t>(after) >= byteCount)
                    offset = static_cast<off_t>(after - static_cast<long>(byteCount));
            } else if (before >= 0) {
                offset = static_cast<off_t>(before);
            }
            if (offset < 0) markFailure(*record, "stdio_position_unavailable");
            else mirrorAt(*record, bytes, byteCount, offset);
        }
    }
    errno = operationErrno;
    return written;
}

int interposed_fseek(FILE* stream, long offset, int whence) {
    if (!g_captureConfigured.load(std::memory_order_acquire)) return ::fseek(stream, offset, whence);
    const int entryErrno = errno;
    auto realFseek = &::fseek;
    errno = entryErrno;
    if (g_bypass || !g_captureConfigured.load(std::memory_order_acquire)) return realFseek(stream, offset, whence);
    auto record = recordForStream(stream);
    if (!record) {
        BypassGuard guard;
        errno = entryErrno;
        return realFseek(stream, offset, whence);
    }
    std::unique_lock<std::mutex> lock(record->mutex);
    BypassGuard guard;
    errno = entryErrno;
    return realFseek(stream, offset, whence);
}

long interposed_ftell(FILE* stream) {
    if (!g_captureConfigured.load(std::memory_order_acquire)) return ::ftell(stream);
    const int entryErrno = errno;
    auto realFtell = &::ftell;
    errno = entryErrno;
    if (g_bypass || !g_captureConfigured.load(std::memory_order_acquire)) return realFtell(stream);
    auto record = recordForStream(stream);
    if (!record) {
        BypassGuard guard;
        errno = entryErrno;
        return realFtell(stream);
    }
    std::unique_lock<std::mutex> lock(record->mutex);
    BypassGuard guard;
    errno = entryErrno;
    return realFtell(stream);
}

ssize_t interposed_write(int fd, const void* bytes, size_t count) {
    if (!g_captureConfigured.load(std::memory_order_acquire)) return ::write(fd, bytes, count);
    const int entryErrno = errno;
    auto realWrite = &::write;
    errno = entryErrno;
    if (g_bypass || !g_captureConfigured.load(std::memory_order_acquire)) return realWrite(fd, bytes, count);
    auto record = recordForDescriptor(fd);
    if (!record) {
        BypassGuard guard;
        return realWrite(fd, bytes, count);
    }
    std::unique_lock<std::mutex> lock(record->mutex);
    if (record->stream && !record->closed && !record->failed && record->captureFd >= 0) {
        markFailure(*record, "mixed_stdio_descriptor_io_unsupported");
        BypassGuard guard;
        errno = entryErrno;
        return realWrite(fd, bytes, count);
    }
    if (record->closed || record->failed || record->captureFd < 0) {
        BypassGuard guard;
        errno = entryErrno;
        return realWrite(fd, bytes, count);
    }

    off_t before = -1;
    struct stat sourceStat{};
    if (record->append) {
        if (fstat(fd, &sourceStat) == 0 && sourceStat.st_size >= 0 &&
            static_cast<uint64_t>(sourceStat.st_size) == record->logicalSize) {
            before = sourceStat.st_size;
        } else {
            markFailure(*record, "append_source_changed_or_prefix_missing");
        }
    } else {
        before = lseek(fd, 0, SEEK_CUR);
        if (before < 0) markFailure(*record, "descriptor_position_unavailable");
    }

    ssize_t written;
    int operationErrno;
    {
        BypassGuard guard;
        errno = entryErrno;
        written = realWrite(fd, bytes, count);
        operationErrno = errno;
    }
    if (written > 0 && !record->failed) {
        off_t offset = before;
        if (record->append) {
            if (fstat(fd, &sourceStat) == 0 && sourceStat.st_size >= written)
                offset = sourceStat.st_size - written;
            else
                offset = -1;
        }
        if (offset < 0) markFailure(*record, "descriptor_position_unavailable");
        else mirrorAt(*record, bytes, static_cast<size_t>(written), offset);
    }
    errno = operationErrno;
    return written;
}

int interposed_fclose(FILE* stream) {
    if (!g_captureConfigured.load(std::memory_order_acquire)) return ::fclose(stream);
    const int entryErrno = errno;
    auto realFclose = &::fclose;
    errno = entryErrno;
    if (g_bypass || !g_captureConfigured.load(std::memory_order_acquire)) return realFclose(stream);
    auto record = recordForStream(stream);
    if (!record) {
        BypassGuard guard;
        return realFclose(stream);
    }
    std::unique_lock<std::mutex> lock(record->mutex);
    int result;
    int operationErrno;
    {
        BypassGuard guard;
        errno = entryErrno;
        result = realFclose(stream);
        operationErrno = errno;
    }
    unregisterStream(stream, record);
    if (record->sourceFd >= 0) unregisterDescriptor(record->sourceFd, record);
    if (!record->finalized) finalizeCapture(*record, result == 0, result);
    errno = operationErrno;
    return result;
}

int interposed_close(int fd) {
    if (!g_captureConfigured.load(std::memory_order_acquire)) return ::close(fd);
    const int entryErrno = errno;
    auto realClose = &::close;
    errno = entryErrno;
    if (g_bypass || !g_captureConfigured.load(std::memory_order_acquire)) return realClose(fd);
    auto record = recordForDescriptor(fd);
    if (!record) {
        BypassGuard guard;
        return realClose(fd);
    }
    std::unique_lock<std::mutex> lock(record->mutex);
    int result;
    int operationErrno;
    {
        BypassGuard guard;
        errno = entryErrno;
        result = realClose(fd);
        operationErrno = errno;
    }
    unregisterDescriptor(fd, record);
    if (!record->finalized) finalizeCapture(*record, result == 0, result);
    errno = operationErrno;
    return result;
}

#define DOS2_INTERPOSE(replacement, original) \
    __attribute__((used, section("__DATA,__interpose,interposing"))) \
    static const struct { const void* replacement; const void* original; } \
        interpose_##replacement = { reinterpret_cast<const void*>(replacement), \
                                    reinterpret_cast<const void*>(original) }

DOS2_INTERPOSE(interposed_fopen, fopen);
DOS2_INTERPOSE(interposed_fwrite, fwrite);
DOS2_INTERPOSE(interposed_fclose, fclose);
DOS2_INTERPOSE(interposed_fseek, fseek);
DOS2_INTERPOSE(interposed_ftell, ftell);
DOS2_INTERPOSE(interposed_open, open);
DOS2_INTERPOSE(interposed_openat, openat);
DOS2_INTERPOSE(interposed_write, write);
DOS2_INTERPOSE(interposed_close, close);

} // namespace
