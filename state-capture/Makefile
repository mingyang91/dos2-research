CXX := xcrun clang++
CXXFLAGS := -std=c++17 -O2 -Wall -Wextra -arch x86_64 -fobjc-arc
LDFLAGS := -dynamiclib -framework Cocoa -framework Foundation -pthread

.PHONY: all test clean
all: build/libdos2capture.dylib

build/libdos2capture.dylib: native/capture.mm
	mkdir -p build
	$(CXX) $(CXXFLAGS) $< $(LDFLAGS) -Wl,-install_name,@rpath/libdos2capture.dylib -o build/libdos2capture.pending.dylib
	mv -f build/libdos2capture.pending.dylib $@

build/native-smoke: tests/native_smoke.cpp
	mkdir -p build
	$(CXX) -std=c++17 -O2 -arch x86_64 $< -o $@

test: all build/native-smoke
	python3 -m unittest -v test_decoder test_native

clean:
	rm -f build/libdos2capture.dylib build/libdos2capture.pending.dylib build/native-smoke
