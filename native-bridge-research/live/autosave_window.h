// autosave_window.h — which window of a process the autosave timer posts F5 into.
//
// The timer runs inside the game process, so it can only post into that
// process's own event queue. NSApp.keyWindow and NSApp.mainWindow are nil
// whenever the process is not the frontmost app, so the timer asks the window
// server which window the process still owns.
//
// kCGWindowListOptionOnScreenOnly lists only windows on the active Space. A
// fullscreen game occupies its own Space, so while the user works in another
// app that Space is inactive and none of the game's windows appear in that
// list — the process still holds them. Query every window instead, and prefer
// an on-screen entry when one exists.
//
// Filters: layer 0 (the game's loading overlay sits at layer 3), alpha above
// zero (stale shadows report alpha 0), and at least 320x240 (the strips beside
// the main window are 30-44 points tall). The largest surviving window wins.

#import <Cocoa/Cocoa.h>
#import <CoreGraphics/CoreGraphics.h>

#include <sys/types.h>

struct OwnWindowInfo {
    bool found = false;
    bool onScreen = false;
    NSInteger number = 0;
    double area = 0.0;
};

static inline OwnWindowInfo FindOwnProcessWindowForPid(pid_t pid) {
    OwnWindowInfo best;
    CFArrayRef list = CGWindowListCopyWindowInfo(
        kCGWindowListOptionAll | kCGWindowListExcludeDesktopElements, kCGNullWindowID);
    if (list == nullptr) return best;
    for (NSDictionary *entry in (__bridge NSArray *)list) {
        if ([entry[(id)kCGWindowOwnerPID] intValue] != pid) continue;
        if ([entry[(id)kCGWindowLayer] intValue] != 0) continue;
        if ([entry[(id)kCGWindowAlpha] doubleValue] < 0.01) continue;
        NSDictionary *bounds = entry[(id)kCGWindowBounds];
        const double width = [bounds[@"Width"] doubleValue];
        const double height = [bounds[@"Height"] doubleValue];
        if (width < 320 || height < 240) continue;
        const bool on_screen = [entry[(id)kCGWindowIsOnscreen] boolValue] != 0;
        const double area = width * height;
        if (best.found) {
            if (on_screen != best.onScreen) {
                if (!on_screen) continue;
            } else if (area <= best.area) {
                continue;
            }
        }
        best.found = true;
        best.onScreen = on_screen;
        best.number = [entry[(id)kCGWindowNumber] integerValue];
        best.area = area;
    }
    CFRelease(list);
    return best;
}
