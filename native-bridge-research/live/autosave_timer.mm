// autosave_timer.mm — timed in-process quick save for Divinity: Original Sin 2 (macOS).
//
// Loaded into the game process by the existing Steam launch chain
// (DOS2VolumeFix/launch.sh -> steam_launch.py -> DYLD_INSERT_LIBRARIES).
// A background thread wakes every `interval_seconds`, posts F5 (the game's
// Quick Save key) to this process's own NSApplication, then confirms the save
// by watching QuickSave_*/<name>.lsv modification times. A failed attempt is
// retried once after `retry_delay_seconds`; success or two failures return to
// the normal interval. A SKIP (no usable window) is not retried.
//
// Configuration (re-read at every tick, so edits take effect without restarting):
//   ~/Library/Application Support/DOS2VolumeFix/autosave-timer.json
//   { "enabled": true, "interval_seconds": 300, "first_delay_seconds": 300,
//     "confirm_timeout_seconds": 25, "retry_delay_seconds": 60,
//     "profile": "famer", "honour_mode": false }
//
// Log:
//   ~/Library/Application Support/DOS2VolumeFix/autosave.log
//   "<send time> | OK | QuickSave_3"
//   "<send time> | FAIL attempt=1/2 | no-quicksave-mtime-change | ..."
//   "<send time> | FAIL attempt=2/2 | no-quicksave-mtime-change | ..."
//   "<send time> | SKIP | no-window ..."
//
// Test overrides: DOS2_AUTOSAVE_CONFIG, DOS2_AUTOSAVE_LOG, DOS2_AUTOSAVE_DISABLE=1.

#import <Cocoa/Cocoa.h>
#import <dispatch/dispatch.h>

#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#include <string>

#include "autosave_window.h"

namespace {

constexpr double kDefaultInterval = 300.0;
constexpr double kDefaultConfirm = 25.0;
constexpr double kDefaultRetry = 60.0;
constexpr int kKeyCodeF5 = 96;

struct TimerConfig {
    bool enabled = true;
    bool honourMode = false;
    double interval = kDefaultInterval;
    double firstDelay = kDefaultInterval;
    double confirm = kDefaultConfirm;
    double retryDelay = kDefaultRetry;
    std::string profile = "famer";
};

std::string HomeDirectory() {
    const char *home = getenv("HOME");
    return home && *home ? std::string(home) : std::string(NSHomeDirectory().UTF8String ?: "");
}

std::string EnvOr(const char *name, const std::string &fallback) {
    const char *value = getenv(name);
    return value && *value ? std::string(value) : fallback;
}

// Function-local statics so the paths are built on first use from the timer
// thread, not while dyld is still running this image's initialisers.
const std::string &ConfigPath() {
    static const std::string path = EnvOr(
        "DOS2_AUTOSAVE_CONFIG", HomeDirectory() + "/Library/Application Support/DOS2VolumeFix/autosave-timer.json");
    return path;
}

const std::string &LogPath() {
    static const std::string path = EnvOr(
        "DOS2_AUTOSAVE_LOG", HomeDirectory() + "/Library/Application Support/DOS2VolumeFix/autosave.log");
    return path;
}

std::string StoryDirectory(const std::string &profile) {
    return HomeDirectory() +
           "/Documents/Larian Studios/Divinity Original Sin 2 Definitive Edition/PlayerProfiles/" +
           profile + "/Savegames/Story";
}

double NowReal() {
    struct timeval tv;
    gettimeofday(&tv, nullptr);
    return static_cast<double>(tv.tv_sec) + static_cast<double>(tv.tv_usec) / 1e6;
}

std::string FormatTime(double when) {
    time_t seconds = static_cast<time_t>(when);
    struct tm local;
    localtime_r(&seconds, &local);
    char buffer[32];
    strftime(buffer, sizeof(buffer), "%Y-%m-%d %H:%M:%S", &local);
    return std::string(buffer);
}

void AppendLog(const std::string &message) {
    const std::string &path = LogPath();
    if (path.empty()) return;
    FILE *file = fopen(path.c_str(), "a");
    if (!file) return;
    fprintf(file, "%s\n", message.c_str());
    fflush(file);
    fclose(file);
}

void AppendLine(NSString *line) {
    AppendLog(line.UTF8String ?: "");
}

void Log(NSString *format, ...) {
    va_list arguments;
    va_start(arguments, format);
    NSString *text = [[NSString alloc] initWithFormat:format arguments:arguments];
    va_end(arguments);
    AppendLog(FormatTime(NowReal()) + " | " + (text.UTF8String ?: ""));
}

bool ReadNumber(NSDictionary *object, NSString *key, double *out) {
    id value = object[key];
    if (![value isKindOfClass:[NSNumber class]]) return false;
    const double parsed = [value doubleValue];
    if (!(parsed >= 0.0) || parsed > 7 * 24 * 3600.0) return false;
    *out = parsed;
    return true;
}

bool ReadBool(NSDictionary *object, NSString *key, bool *out) {
    id value = object[key];
    if (![value isKindOfClass:[NSNumber class]]) return false;
    *out = [value boolValue];
    return true;
}

TimerConfig LoadConfig(std::string *error) {
    TimerConfig config;
    config.firstDelay = config.interval;
    NSData *data = [NSData dataWithContentsOfFile:[NSString stringWithUTF8String:ConfigPath().c_str()]];
    if (!data) return config;
    NSError *parseError = nil;
    id parsed = [NSJSONSerialization JSONObjectWithData:data options:0 error:&parseError];
    if (![parsed isKindOfClass:[NSDictionary class]]) {
        *error = parseError ? parseError.localizedDescription.UTF8String : "config is not a JSON object";
        return config;
    }
    NSDictionary *object = parsed;
    ReadBool(object, @"enabled", &config.enabled);
    ReadBool(object, @"honour_mode", &config.honourMode);
    ReadNumber(object, @"interval_seconds", &config.interval);
    if (!ReadNumber(object, @"first_delay_seconds", &config.firstDelay)) {
        config.firstDelay = config.interval;
    }
    ReadNumber(object, @"confirm_timeout_seconds", &config.confirm);
    ReadNumber(object, @"retry_delay_seconds", &config.retryDelay);
    id profile = object[@"profile"];
    if ([profile isKindOfClass:[NSString class]] && [(NSString *)profile length] > 0) {
        config.profile = [(NSString *)profile UTF8String];
    }
    if (config.interval < 5.0) config.interval = 5.0;
    if (config.confirm < 2.0) config.confirm = 2.0;
    if (config.retryDelay < 1.0) config.retryDelay = 1.0;
    return config;
}

// Must run on the main thread. Returns a status token; "posted" means the
// keyDown/keyUp pair was queued into this process's own event stream.
//
// The window is only used for its number: posting into this process's own queue
// does not need the window to be key, focused, or on the active Space, and a
// window on an inactive Space still answers with its number.
NSString *PostQuickSaveOnMainThread() {
    if (![NSThread isMainThread]) {
        __block NSString *result = nil;
        dispatch_sync(dispatch_get_main_queue(), ^{
            result = PostQuickSaveOnMainThread();
        });
        return result;
    }
    NSApplication *app = NSApp;
    if (!app) return @"no-application";
    NSWindow *window = [app keyWindow];
    if (!window) window = [app mainWindow];
    const bool key_window = window && [window isVisible] && ![window isMiniaturized];
    NSInteger window_number = key_window ? [window windowNumber] : 0;
    NSString *source = @"";
    if (!key_window) {
        const OwnWindowInfo own = FindOwnProcessWindowForPid(getpid());
        if (own.found) {
            window_number = own.number;
            source = own.onScreen ? @" by-pid" : @" by-pid-offscreen";
        }
    }
    const bool visible = window_number != 0;
    NSString *state = [NSString stringWithFormat:@"active=%d window=%d%@", [app isActive] ? 1 : 0,
                                                 visible ? 1 : 0, source];
    if (!visible) return [@"no-window " stringByAppendingString:state];
    NSString *characters = @"\uF708";
    const NSEventModifierFlags modifiers = NSEventModifierFlagFunction;
    const NSTimeInterval stamp = [[NSProcessInfo processInfo] systemUptime];
    NSEvent *down = [NSEvent keyEventWithType:NSEventTypeKeyDown
                                     location:NSZeroPoint
                                modifierFlags:modifiers
                                    timestamp:stamp
                                 windowNumber:window_number
                                      context:nil
                                   characters:characters
                  charactersIgnoringModifiers:characters
                                    isARepeat:NO
                                      keyCode:kKeyCodeF5];
    NSEvent *up = [NSEvent keyEventWithType:NSEventTypeKeyUp
                                   location:NSZeroPoint
                              modifierFlags:modifiers
                                  timestamp:stamp
                               windowNumber:window_number
                                    context:nil
                                 characters:characters
                charactersIgnoringModifiers:characters
                                  isARepeat:NO
                                    keyCode:kKeyCodeF5];
    if (!down || !up) return @"event-construction-failed";
    [app postEvent:down atStart:NO];
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 80 * NSEC_PER_MSEC), dispatch_get_main_queue(), ^{
        [NSApp postEvent:up atStart:NO];
    });
    return [@"posted " stringByAppendingString:state];
}

bool IsDirectory(NSString *path) {
    BOOL directory = NO;
    return [[NSFileManager defaultManager] fileExistsAtPath:path isDirectory:&directory] && directory;
}

// Returns the QuickSave_* directory whose .lsv was written at or after
// `sentAt`, or nil when the confirmation window expires.
NSString *WaitForConfirmedSave(NSString *story, double sentAt, double timeout) {
    NSFileManager *files = [NSFileManager defaultManager];
    const double deadline = NowReal() + timeout;
    while (NowReal() < deadline) {
        for (NSString *name in [files contentsOfDirectoryAtPath:story error:nil]) {
            if (![name hasPrefix:@"QuickSave"]) continue;
            NSString *directory = [story stringByAppendingPathComponent:name];
            if (!IsDirectory(directory)) continue;
            for (NSString *member in [files contentsOfDirectoryAtPath:directory error:nil]) {
                if (![[member lowercaseString] hasSuffix:@".lsv"]) continue;
                NSDictionary *attributes = [files attributesOfItemAtPath:
                    [directory stringByAppendingPathComponent:member] error:nil];
                NSDate *modified = attributes[NSFileModificationDate];
                if (modified && [modified timeIntervalSince1970] >= sentAt - 2.0) {
                    return name;
                }
            }
        }
        usleep(500 * 1000);
    }
    return nil;
}

void SleepSeconds(double seconds) {
    if (!(seconds > 0.0)) return;
    struct timespec pause = {static_cast<time_t>(seconds),
                             static_cast<long>((seconds - static_cast<time_t>(seconds)) * 1e9)};
    nanosleep(&pause, nullptr);
}

void *TimerThread(void *) {
    pthread_setname_np("dos2-autosave");
    @autoreleasepool {
        std::string error;
        TimerConfig config = LoadConfig(&error);
        if (!error.empty()) Log(@"CONFIG | %s", error.c_str());
        if (!config.enabled) {
            Log(@"DISABLED | config enabled=false");
            return nullptr;
        }
        if (config.honourMode) {
            Log(@"DISABLED | honour_mode=true (single save slot; timer stays off)");
            return nullptr;
        }
        std::string storyPath = StoryDirectory(config.profile);
        Log(@"START | interval=%.0fs first_delay=%.0fs confirm=%.0fs retry=%.0fs profile=%s story=%s",
            config.interval, config.firstDelay, config.confirm, config.retryDelay,
            config.profile.c_str(), storyPath.c_str());
        std::string lastConfigError;
        double delay = config.firstDelay;
        for (;;) {
            SleepSeconds(delay);
            @autoreleasepool {
                TimerConfig tick = LoadConfig(&error);
                if (!error.empty() && error != lastConfigError) {
                    Log(@"CONFIG | %s", error.c_str());
                    lastConfigError = error;
                }
                if (!tick.enabled) {
                    Log(@"DISABLED | config enabled=false");
                    return nullptr;
                }
                if (tick.honourMode) {
                    Log(@"DISABLED | honour_mode=true (single save slot; timer stays off)");
                    return nullptr;
                }
                if (tick.profile != config.profile) {
                    config.profile = tick.profile;
                    storyPath = StoryDirectory(config.profile);
                    Log(@"CONFIG | profile switched to %s", config.profile.c_str());
                }
                NSString *story = [NSString stringWithUTF8String:storyPath.c_str()];
                for (int attempt = 1; attempt <= 2; ++attempt) {
                    const double sentAt = NowReal();
                    NSString *posted = PostQuickSaveOnMainThread();
                    NSString *sentText = [NSString stringWithUTF8String:FormatTime(sentAt).c_str()];
                    if (![posted hasPrefix:@"posted"]) {
                        AppendLine([NSString stringWithFormat:@"%@ | SKIP | %@", sentText, posted]);
                        break;
                    }
                    NSString *slot = WaitForConfirmedSave(story, sentAt, tick.confirm);
                    if (slot) {
                        AppendLine([NSString stringWithFormat:@"%@ | OK | %@ | %@", sentText, slot, posted]);
                        break;
                    }
                    AppendLine([NSString stringWithFormat:@"%@ | FAIL attempt=%d/2 | no-quicksave-mtime-change | %@",
                                                           sentText, attempt, posted]);
                    if (attempt == 2) break;
                    SleepSeconds(tick.retryDelay);
                }
                config.interval = tick.interval;
                config.confirm = tick.confirm;
                config.retryDelay = tick.retryDelay;
                delay = tick.interval;
            }
        }
    }
    return nullptr;
}

void Start() {
    const char *disabled = getenv("DOS2_AUTOSAVE_DISABLE");
    if (disabled && std::string(disabled) == "1") {
        AppendLog(FormatTime(NowReal()) + " | DISABLED | DOS2_AUTOSAVE_DISABLE=1");
        return;
    }
    pthread_t thread;
    if (pthread_create(&thread, nullptr, TimerThread, nullptr) == 0) {
        pthread_detach(thread);
    } else {
        AppendLog(FormatTime(NowReal()) + " | FAIL | could not start timer thread");
    }
}

}  // namespace

// Defer the start until the image's initialisers and the main queue have run;
// creating the timer thread directly here can race the dylib's static init.
__attribute__((constructor)) static void Dos2AutosaveInit() {
    dispatch_async(dispatch_get_main_queue(), ^{
        Start();
    });
}
