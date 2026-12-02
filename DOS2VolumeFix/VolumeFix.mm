#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#import <objc/runtime.h>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <mutex>
#include <unistd.h>

static char kSimpleIMP, kReflectionIMP, kEncoderIMP, kPipelineOwner;
static NSString *__strong gSource;
static id<MTLDevice> __strong gLibraryDevice;
static id<MTLLibrary> __strong gLibrary;
static bool gLibraryAttempted = false;
static std::mutex gLibraryMutex;
static thread_local unsigned gCreationDepth = 0;

@interface DOS2VolumeIMP : NSObject {
@public
    IMP value;
}
@end
@implementation DOS2VolumeIMP
@end

@interface DOS2VolumeReplacement : NSObject {
@public
    id<MTLRenderPipelineState> alternate;
    NSString *fragmentName;
    std::atomic<bool> logged;
}
@end
@implementation DOS2VolumeReplacement
@end

static IMP originalIMP(Class cls, const void *key) {
    for (Class current = cls; current; current = class_getSuperclass(current)) {
        DOS2VolumeIMP *box = objc_getAssociatedObject((id)current, key);
        if (box) return box->value;
    }
    return nullptr;
}

static bool hook(Class cls, SEL selector, IMP replacement, const void *key) {
    if (objc_getAssociatedObject((id)cls, key)) return true;
    Method method = class_getInstanceMethod(cls, selector);
    if (!method) return false;
    IMP previous = method_getImplementation(method);
    if (!previous || previous == replacement) return false;
    DOS2VolumeIMP *box = [DOS2VolumeIMP new];
    box->value = previous;
    objc_setAssociatedObject((id)cls, key, box, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    if (!class_addMethod(cls, selector, replacement, method_getTypeEncoding(method))) {
        method_setImplementation(class_getInstanceMethod(cls, selector), replacement);
    }
    return true;
}

static bool selected(id<MTLFunction> function) {
    NSString *name = function.name;
    return [name isEqualToString:@"LightVolumePS"] ||
           [name isEqualToString:@"LightVolumeTexturedLightSpace"] ||
           [name isEqualToString:@"LightVolumeTexturedScreenSpace"];
}

static void metalError(NSString *fragment, const char *stage, NSError *error) {
    fprintf(stderr, "DOS2_VOLUME_FIX_ERROR fragment=%s stage=%s detail=%.512s\n",
            fragment.UTF8String ?: "unknown", stage,
            error.localizedDescription.UTF8String ?: "Metal operation failed");
}

static id<MTLLibrary> boundedLibrary(id<MTLDevice> device) {
    std::lock_guard<std::mutex> lock(gLibraryMutex);
    if (gLibraryDevice != device) {
        gLibraryDevice = device;
        gLibrary = nil;
        gLibraryAttempted = false;
    }
    if (!gLibraryAttempted) {
        gLibraryAttempted = true;
        NSError *error = nil;
        MTLCompileOptions *options = [MTLCompileOptions new];
        options.languageVersion = (MTLLanguageVersion)((1U << 16) | 2U);
        options.fastMathEnabled = YES;
        gLibrary = [device newLibraryWithSource:gSource options:options error:&error];
        if (!gLibrary) metalError(@"all", "compile", error);
    }
    return gLibrary;
}

struct CreatingPipeline {
    CreatingPipeline() { ++gCreationDepth; }
    ~CreatingPipeline() { --gCreationDepth; }
};

static void buildReplacement(id<MTLDevice> device,
                             MTLRenderPipelineDescriptor *descriptor,
                             id<MTLRenderPipelineState> original) {
    if (!original) return;
    @synchronized ((id)original) {
        if (objc_getAssociatedObject(original, &kPipelineOwner)) return;
        DOS2VolumeReplacement *owner = [DOS2VolumeReplacement new];
        owner->fragmentName = descriptor.fragmentFunction.name;
        owner->logged.store(false, std::memory_order_relaxed);
        id<MTLLibrary> library = boundedLibrary(device);
        if (library) {
            id<MTLFunction> fragment = [library newFunctionWithName:owner->fragmentName];
            if (fragment) {
                MTLRenderPipelineDescriptor *copy = [descriptor copy];
                copy.fragmentFunction = fragment;
                NSError *error = nil;
                owner->alternate = [device newRenderPipelineStateWithDescriptor:copy error:&error];
                if (!owner->alternate) metalError(owner->fragmentName, "pipeline", error);
            } else {
                fprintf(stderr, "DOS2_VOLUME_FIX_ERROR fragment=%s stage=function_lookup\n", owner->fragmentName.UTF8String);
            }
        }
        objc_setAssociatedObject(original, &kPipelineOwner, owner, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
        fprintf(stderr, "DOS2_VOLUME_FIX_PIPELINE fragment=%s bounded=%s\n",
                owner->fragmentName.UTF8String, owner->alternate ? "ready" : "unavailable");
    }
}

typedef id<MTLRenderPipelineState> (*SimpleCreation)(id, SEL, MTLRenderPipelineDescriptor *, NSError **) __attribute__((ns_returns_retained));
typedef id<MTLRenderPipelineState> (*ReflectionCreation)(id, SEL, MTLRenderPipelineDescriptor *, MTLPipelineOption, MTLAutoreleasedRenderPipelineReflection *, NSError **) __attribute__((ns_returns_retained));

static id<MTLRenderPipelineState> createSimple(id self, SEL selector,
                                              MTLRenderPipelineDescriptor *descriptor,
                                              NSError **error) __attribute__((ns_returns_retained)) {
    auto original = reinterpret_cast<SimpleCreation>(originalIMP(object_getClass(self), &kSimpleIMP));
    if (!original) return nil;
    if (gCreationDepth || !selected(descriptor.fragmentFunction)) return original(self, selector, descriptor, error);
    CreatingPipeline guard;
    id<MTLRenderPipelineState> result = original(self, selector, descriptor, error);
    buildReplacement((id<MTLDevice>)self, descriptor, result);
    return result;
}

static id<MTLRenderPipelineState> createReflection(id self, SEL selector,
                                                  MTLRenderPipelineDescriptor *descriptor,
                                                  MTLPipelineOption options,
                                                  MTLAutoreleasedRenderPipelineReflection *reflection,
                                                  NSError **error) __attribute__((ns_returns_retained)) {
    auto original = reinterpret_cast<ReflectionCreation>(originalIMP(object_getClass(self), &kReflectionIMP));
    if (!original) return nil;
    if (gCreationDepth || !selected(descriptor.fragmentFunction)) return original(self, selector, descriptor, options, reflection, error);
    CreatingPipeline guard;
    id<MTLRenderPipelineState> result = original(self, selector, descriptor, options, reflection, error);
    buildReplacement((id<MTLDevice>)self, descriptor, result);
    return result;
}

static void bindPipeline(id self, SEL selector, id<MTLRenderPipelineState> requested) {
    auto original = reinterpret_cast<void (*)(id, SEL, id<MTLRenderPipelineState>)>(originalIMP(object_getClass(self), &kEncoderIMP));
    if (!original) return;
    DOS2VolumeReplacement *owner = objc_getAssociatedObject(requested, &kPipelineOwner);
    original(self, selector, owner && owner->alternate ? owner->alternate : requested);
    if (owner && !owner->logged.exchange(true, std::memory_order_relaxed)) {
        fprintf(stderr, "DOS2_VOLUME_FIX_BIND fragment=%s mode=bounded outcome=%s\n",
                owner->fragmentName.UTF8String, owner->alternate ? "applied" : "fallback");
    }
}

static bool installHooks() {
    id<MTLDevice> device = MTLCreateSystemDefaultDevice();
    if (!device) return false;
    id<MTLCommandQueue> queue = [device newCommandQueue];
    id<MTLCommandBuffer> command = [queue commandBuffer];
    MTLTextureDescriptor *textureDescriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm width:1 height:1 mipmapped:NO];
    textureDescriptor.usage = MTLTextureUsageRenderTarget;
    id<MTLTexture> texture = [device newTextureWithDescriptor:textureDescriptor];
    if (!command || !texture) return false;
    MTLRenderPassDescriptor *pass = [MTLRenderPassDescriptor renderPassDescriptor];
    pass.colorAttachments[0].texture = texture;
    pass.colorAttachments[0].loadAction = MTLLoadActionDontCare;
    pass.colorAttachments[0].storeAction = MTLStoreActionDontCare;
    id<MTLRenderCommandEncoder> encoder = [command renderCommandEncoderWithDescriptor:pass];
    if (!encoder) return false;
    Class encoderClass = object_getClass(encoder);
    [encoder endEncoding];
    Class deviceClass = object_getClass(device);
    bool simple = hook(deviceClass, @selector(newRenderPipelineStateWithDescriptor:error:), (IMP)createSimple, &kSimpleIMP);
    bool reflection = hook(deviceClass, @selector(newRenderPipelineStateWithDescriptor:options:reflection:error:), (IMP)createReflection, &kReflectionIMP);
    bool binding = hook(encoderClass, @selector(setRenderPipelineState:), (IMP)bindPipeline, &kEncoderIMP);
    fprintf(stderr, "DOS2_VOLUME_FIX_HOOKS device=%s encoder=%s simple=%d reflection=%d binding=%d\n",
            class_getName(deviceClass), class_getName(encoderClass), simple, reflection, binding);
    return simple && reflection && binding;
}

__attribute__((constructor)) static void initializeFix() {
    unsetenv("DYLD_INSERT_LIBRARIES");
    @autoreleasepool {
        if (![[NSProcessInfo processInfo].processName isEqualToString:@"Divinity - Original Sin 2"]) return;
        NSString *sourcePath = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/DOS2VolumeFix/VolumeFix.metal"];
        NSError *error = nil;
        gSource = [[NSString alloc] initWithContentsOfFile:sourcePath encoding:NSUTF8StringEncoding error:&error];
        if (!gSource) {
            metalError(@"all", "source", error);
            return;
        }
        fprintf(stderr, "DOS2_VOLUME_FIX_READY pid=%d mode=bounded hooks=%s\n", getpid(), installHooks() ? "ready" : "unavailable");
    }
}
