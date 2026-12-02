#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <dlfcn.h>
#include <pthread.h>

extern "C" void native_delete_data(void*, bool)
    __asm("__ZN7COsiris13DeleteAllDataEb");
extern "C" void native_delete_object()
    __asm("__ZN7COsiris18DeleteOsirisObjectEv");

struct Allocator;
using Allocate = void* (*)(Allocator*, std::size_t, int);
using Free = void (*)(Allocator*, void*, int);
struct VTable { Allocate allocate; Free free; };
struct Allocator { const VTable* table; std::size_t allocated; std::size_t freed; };

void* allocate(Allocator* allocator, std::size_t size, int) {
    void* memory = std::malloc(size);
    if (memory) ++allocator->allocated;
    return memory;
}
void release(Allocator* allocator, void* memory, int) {
    if (memory) {
        ++allocator->freed;
        std::free(memory);
    }
}
const VTable table{allocate, release};
Allocator allocator{&table, 0, 0};

int main(int argc, char** argv) {
    if (argc != 2) return 2;
    void* library = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!library) { std::fprintf(stderr, "%s\n", dlerror()); return 3; }
    auto create = reinterpret_cast<void (*)(void*)>(
        dlsym(library, "_ZN7COsiris18CreateOsirisObjectEP16IMemoryAllocator"));
    auto get = reinterpret_cast<void* (*)()>(
        dlsym(library, "_ZN7COsiris15GetOsirisObjectEv"));
    if (!create || !get || get()) return 4;
    create(&allocator);
    if (!get()) return 5;
    native_delete_data(get(), false);
    native_delete_object();
    if (get() || allocator.allocated != allocator.freed) return 6;
    std::uint64_t tid = 0;
    pthread_threadid_np(nullptr, &tid);
    std::printf("{\"ok\":true,\"tid\":\"%llu\",\"allocated\":%zu,\"freed\":%zu}\n",
                static_cast<unsigned long long>(tid), allocator.allocated, allocator.freed);
    std::fflush(stdout);
    // The parent releases stdin only after the observer has drained its log.
    (void)std::getchar();
    return 0;
}
