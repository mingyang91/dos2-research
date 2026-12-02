#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <dlfcn.h>

namespace {

struct ArgumentDesc {
    std::uint8_t type;
    std::uint8_t padding[7];
    union Value {
        const char* string;
        std::int32_t int32;
        std::int64_t int64;
        float real;
        std::uintptr_t bits;
    } value;
    ArgumentDesc* next;
};

static_assert(offsetof(ArgumentDesc, type) == 0);
static_assert(offsetof(ArgumentDesc, value) == 8);
static_assert(offsetof(ArgumentDesc, next) == 16);
static_assert(sizeof(ArgumentDesc) == 24);

using Allocate = void* (*)(void*, std::size_t, int);
using Free = void (*)(void*, void*, int);
struct AllocatorVTable {
    Allocate allocate;
    Free free;
};
struct HostAllocator {
    const AllocatorVTable* vtable;
    std::size_t allocations;
    std::size_t frees;
    std::size_t outstanding;
};

void* HostAllocate(void* self, std::size_t size, int clear) noexcept
{
    auto* allocator = static_cast<HostAllocator*>(self);
    void* memory = std::malloc(size);
    if (memory != nullptr) {
        ++allocator->allocations;
        ++allocator->outstanding;
        if (clear != 0) {
            std::memset(memory, 0, size);
        }
    }
    return memory;
}

void HostFree(void* self, void* memory, int) noexcept
{
    if (memory != nullptr) {
        auto* allocator = static_cast<HostAllocator*>(self);
        ++allocator->frees;
        if (allocator->outstanding != 0) {
            --allocator->outstanding;
        }
        std::free(memory);
    }
}

const AllocatorVTable kAllocatorVTable{HostAllocate, HostFree};
HostAllocator gAllocator{&kAllocatorVTable, 0, 0, 0};

struct TypedValueStorage {
    alignas(std::max_align_t) unsigned char bytes[64];
};

struct Sample {
    TypedValueStorage typedValue;
    ArgumentDesc* desc;
    bool constructed;
};

struct Result {
    std::uint8_t typeIds[5];
    std::int32_t int32;
    std::int64_t int64;
    float real;
    char string[64];
    char guidString[64];
};

using CreateOsirisObject = void (*)(void*);
using DeleteOsirisObject = void (*)();
using GetPointer = void* (*)();
using TypedValueCtorI32 = void (*)(void*, std::int32_t);
using TypedValueCtorI64 = void (*)(void*, long long);
using TypedValueCtorFloat = void (*)(void*, float);
using TypedValueCtorString = void (*)(void*, char*, bool);
using TypedValueDtor = void (*)(void*);
using TypedValueToArgumentDesc = ArgumentDesc* (*)(const void*);
using ArgumentDescDtor = void (*)(ArgumentDesc*);

void PrintJsonString(const char* text)
{
    std::putchar('"');
    if (text != nullptr) {
        for (const unsigned char* p = reinterpret_cast<const unsigned char*>(text); *p != 0; ++p) {
            switch (*p) {
            case '"': std::fputs("\\\"", stdout); break;
            case '\\': std::fputs("\\\\", stdout); break;
            case '\b': std::fputs("\\b", stdout); break;
            case '\f': std::fputs("\\f", stdout); break;
            case '\n': std::fputs("\\n", stdout); break;
            case '\r': std::fputs("\\r", stdout); break;
            case '\t': std::fputs("\\t", stdout); break;
            default:
                if (*p < 0x20) {
                    std::printf("\\u%04x", static_cast<unsigned int>(*p));
                } else {
                    std::putchar(*p);
                }
                break;
            }
        }
    }
    std::putchar('"');
}

void PrintError(const char* error)
{
    std::fputs("{\"ok\":false,\"error\":", stdout);
    PrintJsonString(error);
    std::fputs("}\n", stdout);
}

template <typename Function>
Function Resolve(void* library, const char* symbol)
{
    dlerror();
    void* address = dlsym(library, symbol);
    const char* error = dlerror();
    if (error != nullptr || address == nullptr) {
        return nullptr;
    }
    return reinterpret_cast<Function>(address);
}

void DestroyDescriptors(Sample* samples, std::size_t count,
    ArgumentDescDtor destroyDesc, bool linked)
{
    if (linked) {
        if (samples[0].desc != nullptr) {
            destroyDesc(samples[0].desc);
            HostFree(&gAllocator, samples[0].desc, 0);
        }
        for (std::size_t i = 0; i < count; ++i) {
            samples[i].desc = nullptr;
        }
        return;
    }

    for (std::size_t i = 0; i < count; ++i) {
        if (samples[i].desc != nullptr) {
            destroyDesc(samples[i].desc);
            HostFree(&gAllocator, samples[i].desc, 0);
            samples[i].desc = nullptr;
        }
    }
}

void PrintSuccess(const char* libraryPath, const Result& result)
{
    std::fputs("{\"ok\":true,\"library\":", stdout);
    PrintJsonString(libraryPath);
    std::fputs(",\"architecture\":\"x86_64\",\"abi\":{\"argument_desc_size\":24,\"type_offset\":0,\"value_offset\":8,\"next_offset\":16,\"allocator_slots\":[\"Alloc(size_t,int)\",\"Free(void*,int)\"]},\"values\":[", stdout);
    std::printf("{\"name\":\"int32\",\"type_id\":%u,\"value\":%d},",
        static_cast<unsigned int>(result.typeIds[0]), result.int32);
    std::printf("{\"name\":\"int64\",\"type_id\":%u,\"value\":%lld},",
        static_cast<unsigned int>(result.typeIds[1]), static_cast<long long>(result.int64));
    std::printf("{\"name\":\"real\",\"type_id\":%u,\"value\":%.9g},",
        static_cast<unsigned int>(result.typeIds[2]), static_cast<double>(result.real));
    std::fputs("{\"name\":\"string\",\"type_id\":", stdout);
    std::printf("%u,\"value\":", static_cast<unsigned int>(result.typeIds[3]));
    PrintJsonString(result.string);
    std::fputs("},{\"name\":\"guid_string\",\"type_id\":", stdout);
    std::printf("%u,\"value\":", static_cast<unsigned int>(result.typeIds[4]));
    PrintJsonString(result.guidString);
    std::printf("}],\"chain_nodes\":5,\"strings_copied\":true,\"allocator_calls\":{\"scope\":\"host IMemoryAllocator callbacks only\",\"alloc\":%zu,\"free\":%zu,\"outstanding_after_native_cleanup\":%zu},\"scope\":{\"empty_osiris_created\":true,\"empty_osiris_destroyed\":true,\"game_query_or_call\":false,\"game_world_or_save_access\":false}}\n",
        gAllocator.allocations, gAllocator.frees, gAllocator.outstanding);
}

} // namespace

int main(int argc, char** argv)
{
    if (argc != 2) {
        PrintError("usage: argument_probe <libOsirisDLL.dylib>");
        return 2;
    }

    void* library = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (library == nullptr) {
        PrintError(dlerror());
        return 1;
    }

    auto createOsirisObject = Resolve<CreateOsirisObject>(library,
        "_ZN7COsiris18CreateOsirisObjectEP16IMemoryAllocator");
    auto getOsirisObject = Resolve<GetPointer>(library, "_ZN7COsiris15GetOsirisObjectEv");
    auto getAllocator = Resolve<GetPointer>(library, "_Z12GetAllocatorv");
    auto deleteOsirisObject = Resolve<DeleteOsirisObject>(library, "_ZN7COsiris18DeleteOsirisObjectEv");
    auto ctorI32 = Resolve<TypedValueCtorI32>(library, "_ZN14COsiTypedValueC1Ei");
    auto ctorI64 = Resolve<TypedValueCtorI64>(library, "_ZN14COsiTypedValueC1Ex");
    auto ctorFloat = Resolve<TypedValueCtorFloat>(library, "_ZN14COsiTypedValueC1Ef");
    auto ctorString = Resolve<TypedValueCtorString>(library, "_ZN14COsiTypedValueC1EPcb");
    auto dtorTypedValue = Resolve<TypedValueDtor>(library, "_ZN14COsiTypedValueD1Ev");
    auto toArgumentDesc = Resolve<TypedValueToArgumentDesc>(library,
        "_ZNK14COsiTypedValue13pArgumentDescEv");
    auto dtorArgumentDesc = Resolve<ArgumentDescDtor>(library, "_ZN16COsiArgumentDescD1Ev");

    if (createOsirisObject == nullptr || deleteOsirisObject == nullptr
        || getOsirisObject == nullptr || getAllocator == nullptr
        || ctorI32 == nullptr || ctorI64 == nullptr || ctorFloat == nullptr
        || ctorString == nullptr || dtorTypedValue == nullptr || toArgumentDesc == nullptr
        || dtorArgumentDesc == nullptr) {
        PrintError("one or more required native exports were not found");
        return 1;
    }
    if (getAllocator() != nullptr || getOsirisObject() != nullptr) {
        PrintError("fresh host unexpectedly had an initialized Osiris singleton or allocator");
        return 1;
    }

    try {
        createOsirisObject(&gAllocator);
    } catch (...) {
        PrintError("empty Osiris constructor threw an exception");
        return 1;
    }
    if (getAllocator() != &gAllocator || getOsirisObject() == nullptr) {
        PrintError("empty Osiris initialization did not install the host allocator and singleton");
        return 1;
    }

    char stringValue[] = "native 参数 \"probe\"\n";
    char guidStringValue[] = "00112233-4455-6677-8899-aabbccddeeff";
    Sample samples[5]{};
    Result result{};
    bool linked = false;
    const char* failure = nullptr;

    try {
        ctorI32(samples[0].typedValue.bytes, -123456789);
        samples[0].constructed = true;
        ctorI64(samples[1].typedValue.bytes, 0x102030405060708LL);
        samples[1].constructed = true;
        ctorFloat(samples[2].typedValue.bytes, -123.25f);
        samples[2].constructed = true;
        ctorString(samples[3].typedValue.bytes, stringValue, false);
        samples[3].constructed = true;
        ctorString(samples[4].typedValue.bytes, guidStringValue, true);
        samples[4].constructed = true;

        for (std::size_t i = 0; i < 5; ++i) {
            samples[i].desc = toArgumentDesc(samples[i].typedValue.bytes);
            if (samples[i].desc == nullptr || samples[i].desc->next != nullptr) {
                failure = "pArgumentDesc returned a null node or a prelinked node";
                break;
            }
        }

        if (failure == nullptr
            && (samples[0].desc->type != 1 || samples[0].desc->value.int32 != -123456789)) {
            failure = "native int32 type or union payload did not match";
        }
        if (failure == nullptr
            && (samples[1].desc->type != 2
                || samples[1].desc->value.int64 != static_cast<std::int64_t>(0x102030405060708LL))) {
            failure = "native int64 type or union payload did not match";
        }
        if (failure == nullptr
            && (samples[2].desc->type != 3 || samples[2].desc->value.real != -123.25f)) {
            failure = "native real type or union payload did not match";
        }
        if (failure == nullptr
            && (samples[3].desc->type != 4 || samples[3].desc->value.string == nullptr
                || std::strcmp(samples[3].desc->value.string, stringValue) != 0
                || samples[3].desc->value.string == stringValue)) {
            failure = "native string type, copied pointer, or payload did not match";
        }
        if (failure == nullptr
            && (samples[4].desc->type != 5 || samples[4].desc->value.string == nullptr
                || std::strcmp(samples[4].desc->value.string, guidStringValue) != 0
                || samples[4].desc->value.string == guidStringValue)) {
            failure = "native GUID-string type, copied pointer, or payload did not match";
        }

        if (failure == nullptr) {
            for (std::size_t i = 0; i + 1 < 5; ++i) {
                samples[i].desc->next = samples[i + 1].desc;
            }
            linked = true;
            ArgumentDesc* current = samples[0].desc;
            for (std::size_t i = 0; i < 5; ++i) {
                if (current != samples[i].desc) {
                    failure = "argument next-chain order or pointer offset did not match";
                    break;
                }
                current = current->next;
            }
            if (failure == nullptr && current != nullptr) {
                failure = "argument next-chain was longer than five nodes";
            }
        }
    } catch (...) {
        failure = "native C++ constructor or conversion threw an exception";
    }

    if (failure == nullptr) {
        for (std::size_t i = 0; i < 5; ++i) {
            result.typeIds[i] = samples[i].desc->type;
        }
        result.int32 = samples[0].desc->value.int32;
        result.int64 = samples[1].desc->value.int64;
        result.real = samples[2].desc->value.real;
        std::snprintf(result.string, sizeof(result.string), "%s", samples[3].desc->value.string);
        std::snprintf(result.guidString, sizeof(result.guidString), "%s", samples[4].desc->value.string);
    }

    DestroyDescriptors(samples, 5, dtorArgumentDesc, linked);
    for (std::size_t i = 0; i < 5; ++i) {
        if (samples[i].constructed) {
            dtorTypedValue(samples[i].typedValue.bytes);
            samples[i].constructed = false;
        }
    }

    try {
        deleteOsirisObject();
    } catch (...) {
        if (failure == nullptr) {
            failure = "native empty Osiris destructor threw an exception";
        }
    }
    if (getOsirisObject() != nullptr && failure == nullptr) {
        failure = "native empty Osiris singleton remained after deletion";
    }
    if (failure == nullptr
        && (gAllocator.outstanding != 0 || gAllocator.allocations != gAllocator.frees)) {
        failure = "native allocation and cleanup callbacks did not balance";
    }

    if (failure != nullptr) {
        PrintError(failure);
        return 1;
    }

    PrintSuccess(argv[1], result);
    return 0;
}
