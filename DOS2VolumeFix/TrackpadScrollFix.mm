#import <AppKit/AppKit.h>
#import <objc/runtime.h>
#include <cstdio>
#include <cmath>
#include <cstdlib>
#include <unistd.h>

static constexpr CGFloat kPixelsPerStep = 6.0;
static constexpr NSTimeInterval kMinStepInterval = 1.0 / 30.0;
static constexpr NSTimeInterval kGestureGap = 0.25;
using ScrollWheelIMP = void (*)(id, SEL, NSEvent *);
static ScrollWheelIMP gOriginalScrollWheel = nullptr;
static __thread NSEvent * __unsafe_unretained gSourceEvent = nil;
static __thread CGFloat gForwardedDeltaX = 0;
static __thread CGFloat gForwardedDeltaY = 0;
static __thread unsigned gReportedInputKinds = 0;

struct ScrollState {
    id __unsafe_unretained view;
    CGFloat pending;
    NSTimeInterval lastEvent;
    NSTimeInterval lastStep;
    int axis;
    int direction;
    bool hasEvent;
    bool hasStep;
};
static __thread ScrollState gScrollState = {};

// LSMTLView consumes the event synchronously and copies its numeric deltas.
// An immutable proxy with thread-local context avoids per-event allocation,
// event copies, and changes to the original event shared with AppKit.
@interface DOS2TrackpadEventProxy : NSProxy
@end

@implementation DOS2TrackpadEventProxy
- (CGFloat)scrollingDeltaX {
    return gForwardedDeltaX;
}
- (CGFloat)scrollingDeltaY {
    return gForwardedDeltaY;
}
- (CGFloat)deltaX {
    return gForwardedDeltaX;
}
- (CGFloat)deltaY {
    return gForwardedDeltaY;
}
- (BOOL)hasPreciseScrollingDeltas {
    return gSourceEvent.hasPreciseScrollingDeltas;
}
- (NSMethodSignature *)methodSignatureForSelector:(SEL)selector {
    return [gSourceEvent methodSignatureForSelector:selector];
}
- (void)forwardInvocation:(NSInvocation *)invocation {
    [invocation invokeWithTarget:gSourceEvent];
}
- (BOOL)respondsToSelector:(SEL)selector {
    return [gSourceEvent respondsToSelector:selector];
}
- (BOOL)isKindOfClass:(Class)type {
    return [gSourceEvent isKindOfClass:type];
}
- (Class)class {
    return [gSourceEvent class];
}
@end

static DOS2TrackpadEventProxy *gEventProxy = nil;

static void clearPendingScroll(ScrollState &state) {
    state.pending = 0;
    state.axis = 0;
    state.direction = 0;
}

static bool nextScrollStep(id view, NSEvent *event, CGFloat &x, CGFloat &y) {
    ScrollState &state = gScrollState;
    const NSTimeInterval now = event.timestamp;
    if (!state.hasEvent || state.view != view || now < state.lastEvent ||
        now - state.lastEvent > kGestureGap) {
        state = {};
        state.view = view;
    }
    state.hasEvent = true;
    state.lastEvent = now;

    const NSEventPhase phases = event.phase | event.momentumPhase;
    if (phases & NSEventPhaseBegan) clearPendingScroll(state);
    if (phases & NSEventPhaseCancelled) {
        clearPendingScroll(state);
        return false;
    }

    // Preserve LSMTLView's vertical-first selection for diagonal events.
    const CGFloat deltaY = event.scrollingDeltaY;
    const int axis = deltaY != 0 ? 2 : 1;
    const CGFloat delta = axis == 2 ? deltaY : event.scrollingDeltaX;
    const bool ended = (phases & NSEventPhaseEnded) != 0;
    if (delta == 0) {
        if (ended) clearPendingScroll(state);
        return false;
    }

    const int direction = delta > 0 ? 1 : -1;
    if (state.axis != axis || state.direction != direction) state.pending = 0;
    state.axis = axis;
    state.direction = direction;
    state.pending += std::abs(delta);
    // Keep at most one pending step: fast swipes must not build a delayed tail.
    if (state.pending > kPixelsPerStep) state.pending = kPixelsPerStep;

    const bool ready = state.pending >= kPixelsPerStep &&
        (!state.hasStep || now - state.lastStep >= kMinStepInterval);
    if (ready) {
        state.pending = 0;
        state.hasStep = true;
        state.lastStep = now;
        x = axis == 1 ? direction : 0;
        y = axis == 2 ? direction : 0;
    }
    if (ended) clearPendingScroll(state);
    return ready;
}

static void steppedScrollWheel(id view, SEL selector, NSEvent *event) {
    const bool precise = event.hasPreciseScrollingDeltas;
    const unsigned kind = precise ? 1u : 2u;
    if (!(gReportedInputKinds & kind)) {
        gReportedInputKinds |= kind;
        fprintf(stderr, "DOS2_TRACKPAD_FIX_INPUT precise=%d mode=%s\n",
                precise, precise ? "stepped" : "passthrough");
    }
    if (!precise) {
        gScrollState = {};
        gOriginalScrollWheel(view, selector, event);
        return;
    }

    CGFloat x = 0, y = 0;
    if (!nextScrollStep(view, event, x, y)) return;

    NSEvent * __unsafe_unretained previous = gSourceEvent;
    const CGFloat previousX = gForwardedDeltaX;
    const CGFloat previousY = gForwardedDeltaY;
    gSourceEvent = event;
    gForwardedDeltaX = x;
    gForwardedDeltaY = y;
    @try {
        gOriginalScrollWheel(view, selector, (NSEvent *)gEventProxy);
    } @finally {
        gSourceEvent = previous;
        gForwardedDeltaX = previousX;
        gForwardedDeltaY = previousY;
    }
    if (!(gReportedInputKinds & 4u)) {
        gReportedInputKinds |= 4u;
        fprintf(stderr, "DOS2_TRACKPAD_FIX_FORWARDED first_step=1\n");
    }
}

static bool installTrackpadScrollFix() {
    Class viewClass = objc_lookUpClass("LSMTLView");
    SEL selector = @selector(scrollWheel:);
    Method method = viewClass ? class_getInstanceMethod(viewClass, selector) : nullptr;
    if (!method) {
        fprintf(stderr, "DOS2_TRACKPAD_FIX_ERROR: LSMTLView scrollWheel: is unavailable\n");
        return false;
    }
    if (method_getImplementation(method) == (IMP)steppedScrollWheel) return true;

    gOriginalScrollWheel = (ScrollWheelIMP)method_getImplementation(method);
    gEventProxy = [DOS2TrackpadEventProxy alloc];
    // Add/replace only the game's class, never a method on NSResponder itself.
    class_replaceMethod(viewClass, selector, (IMP)steppedScrollWheel,
                        method_getTypeEncoding(method));
    fprintf(stderr, "DOS2_TRACKPAD_FIX_READY pid=%d mode=stepped pixels_per_step=%.0f max_rate=%.0f precise_only=1\n",
            getpid(), (double)kPixelsPerStep, 1.0 / kMinStepInterval);
    return true;
}

__attribute__((constructor)) static void initializeTrackpadScrollFix() {
    unsetenv("DYLD_INSERT_LIBRARIES");
    @autoreleasepool {
        if (![[NSProcessInfo processInfo].processName
                isEqualToString:@"Divinity - Original Sin 2"]) return;
        installTrackpadScrollFix();
    }
}
