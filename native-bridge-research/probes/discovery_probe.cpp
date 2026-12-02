#include <cstddef>
#include <cstdio>
#include <dlfcn.h>

namespace {

struct Export {
    const char *json_key;
    const char *dlsym_name;
};

// Mach-O nm prints one extra leading underscore; dlsym uses the Itanium ABI
// name (one underscore for C++ mangled names) and the source name for globals.
const Export kExports[] = {
    {"get_osiris_object", "_ZN7COsiris15GetOsirisObjectEv"},
    {"get_function_mappings", "_ZN7COsiris19GetFunctionMappingsEPP11MappingInfoPj"},
    {"free_function_mappings", "_ZN7COsiris20FreeFunctionMappingsEP11MappingInfoj"},
    {"register_div_functions", "_ZN7COsiris20RegisterDIVFunctionsEP19TOsirisInitFunction"},
    {"div_query", "_ZNK4CDIV5queryEjP16COsiArgumentDesc"},
    {"div_call", "_ZNK4CDIV4callEjP16COsiArgumentDesc"},
    {"div_table", "DIV"},
    {"osiris_object_global", "_ZN7COsiris12OsirisObjectE"},
    {"osi_function_man", "OsiFunctionMan"},
    {"osi_goal_man", "OsiGoalMan"},
    {"rete_dbase_factory", "ReteDBaseFactory"},
};

constexpr std::size_t kGetterIndex = 0;

} // namespace

int main(int argc, char **argv)
{
#if !defined(__x86_64__)
    (void)argc;
    (void)argv;
    std::puts("{\"error\":\"requires_x86_64_host\"}");
    return 2;
#else
    if (argc != 2) {
        std::puts("{\"error\":\"usage\",\"expected\":\"discovery_probe <libOsirisDLL.dylib>\"}");
        return 2;
    }

    void *library = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (library == nullptr) {
        const char *error = dlerror();
        std::fprintf(stderr, "dlopen failed: %s\n", error != nullptr ? error : "unknown error");
        std::puts("{\"library_loaded\":false}");
        return 3;
    }

    void *addresses[sizeof(kExports) / sizeof(kExports[0])] = {};
    bool allExportsFound = true;
    for (std::size_t i = 0; i < sizeof(kExports) / sizeof(kExports[0]); ++i) {
        (void)dlerror();
        addresses[i] = dlsym(library, kExports[i].dlsym_name);
        if (addresses[i] == nullptr) {
            allExportsFound = false;
        }
    }

    bool getterCalled = false;
    bool objectPresent = false;
    if (addresses[kGetterIndex] != nullptr) {
        using GetOsirisObject = void *(*)();
        auto getOsirisObject = reinterpret_cast<GetOsirisObject>(addresses[kGetterIndex]);
        // Static disassembly shows this leaf getter only loads the OsirisObject
        // global and returns it; it neither dereferences nor mutates the object.
        objectPresent = getOsirisObject() != nullptr;
        getterCalled = true;
    }

    std::printf("{\"host_arch\":\"x86_64\",\"library_loaded\":true,\"symbols\":{");
    for (std::size_t i = 0; i < sizeof(kExports) / sizeof(kExports[0]); ++i) {
        std::printf("%s\"%s\":%s", i == 0 ? "" : ",", kExports[i].json_key,
            addresses[i] != nullptr ? "true" : "false");
    }
    std::printf("},\"getter_called\":%s,\"osiris_object_present\":%s,"
                "\"runtime_state\":\"%s\",\"function_mappings_called\":false}\n",
        getterCalled ? "true" : "false",
        objectPresent ? "true" : "false",
        getterCalled ? (objectPresent ? "object_present_unverified" : "uninitialized") : "not_probed_missing_getter");

    // GetFunctionMappings is resolved above but deliberately not called. Its
    // static disassembly traverses OsiFunctionMan, allocates through s_Allocator,
    // and may dispatch through _DIV; no such live engine state exists in this host.
    return allExportsFound ? 0 : 4;
#endif
}
