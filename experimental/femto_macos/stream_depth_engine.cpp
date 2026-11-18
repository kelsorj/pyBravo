// Persistent saved-calibration depth processing through the published plugin ABI.
// stdin/stdout carry bounded little-endian messages; diagnostics go to stderr.
#include "k4aplugin.h"

#include <array>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <dlfcn.h>
#include <fstream>
#include <iostream>
#include <poll.h>
#include <stdexcept>
#include <string>
#include <unistd.h>
#include <vector>

namespace {
struct Mode {
    uint32_t width, height;
    k4a_depth_engine_mode_t engine;
};
Mode parse_mode(const std::string &name) {
    if (name == "nfov") return {640, 576, K4A_DEPTH_ENGINE_MODE_LT_NATIVE};
    if (name == "wfov-binned") return {512, 512, K4A_DEPTH_ENGINE_MODE_QUARTER_MEGA_PIXEL};
    throw std::runtime_error("Depth mode must be nfov or wfov-binned");
}

bool read_exact(int fd, void *buffer, size_t size, bool eof_allowed = false) {
    auto *bytes = static_cast<uint8_t *>(buffer);
    size_t done = 0;
    while (done < size) {
        pollfd descriptor{fd, POLLIN, 0};
        const auto readable = poll(&descriptor, 1, 1000);
        if (readable < 0 && errno == EINTR) continue;
        if (readable < 0) throw std::runtime_error("Input poll failed");
        if (!readable) {
            if (done || !eof_allowed)
                std::cerr << "stream_depth_engine input_wait received=" << done << " expected=" << size << '\n';
            continue;
        }
        const auto count = read(fd, bytes + done, size - done);
        if (count < 0 && errno == EINTR) continue;
        if (count < 0) throw std::runtime_error("Input pipe failed");
        if (count == 0) {
            if (eof_allowed && done == 0) return false;
            throw std::runtime_error("Truncated input message");
        }
        done += static_cast<size_t>(count);
    }
    return true;
}

void write_exact(int fd, const void *buffer, size_t size) {
    const auto *bytes = static_cast<const uint8_t *>(buffer);
    size_t done = 0;
    while (done < size) {
        const auto count = write(fd, bytes + done, size - done);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) throw std::runtime_error("Output pipe failed");
        done += static_cast<size_t>(count);
    }
}

uint32_t u32(const uint8_t *b) {
    return uint32_t(b[0]) | uint32_t(b[1]) << 8 | uint32_t(b[2]) << 16 | uint32_t(b[3]) << 24;
}
uint64_t u64(const uint8_t *b) { return uint64_t(u32(b)) | uint64_t(u32(b + 4)) << 32; }
float f32(const uint8_t *b) { const auto bits = u32(b); float value; std::memcpy(&value, &bits, 4); return value; }
void put32(uint8_t *b, uint32_t value) {
    for (int i = 0; i < 4; ++i) b[i] = static_cast<uint8_t>(value >> (8 * i));
}
void put64(uint8_t *b, uint64_t value) { put32(b, static_cast<uint32_t>(value)); put32(b + 4, static_cast<uint32_t>(value >> 32)); }
void put_float(uint8_t *b, float value) { uint32_t bits; std::memcpy(&bits, &value, 4); put32(b, bits); }
void acknowledge(int fd, uint32_t stage, uint64_t sequence, uint32_t bytes) {
    std::array<uint8_t, 20> message{};
    std::memcpy(message.data(), "FDA1", 4);
    put32(message.data() + 4, stage);
    put64(message.data() + 8, sequence);
    put32(message.data() + 16, bytes);
    write_exact(fd, message.data(), message.size());
}

std::vector<uint8_t> calibration_file(const char *path) {
    std::ifstream file(path, std::ios::binary | std::ios::ate);
    const auto length = file.tellg();
    if (!file || length <= 0 || length > 8 * 1024 * 1024)
        throw std::runtime_error("Calibration file is missing, empty, or too large");
    std::vector<uint8_t> data(static_cast<size_t>(length));
    file.seekg(0);
    if (!file.read(reinterpret_cast<char *>(data.data()), length)) throw std::runtime_error("Calibration read failed");
    return data;
}
}

int main(int argc, char **argv) {
    if (argc != 3 && argc != 4) {
        std::cerr << "Usage: stream_depth_engine LIBRARY CALIBRATION_BLOB [nfov|wfov-binned]\n";
        return 2;
    }
    // Keep a dedicated binary reply FD; even vendor stdout diagnostics are
    // redirected to stderr rather than corrupting the protocol.
    const int reply = dup(STDOUT_FILENO);
    if (reply < 0 || dup2(STDERR_FILENO, STDOUT_FILENO) < 0) return 1;
    k4a_plugin_t plugin{};
    k4a_depth_engine_context_t *context = nullptr;
    void *library = nullptr;
    void *codec_library = nullptr;
    try {
        const auto mode = parse_mode(argc == 4 ? argv[3] : "nfov");
        const uint32_t width = mode.width, height = mode.height;
        const uint32_t raw_bytes = width * height * 9 * 2;
        const uint32_t output_bytes = width * height * 4;
        // Lossless transport only; the official engine always receives the
        // same uint16 input words. Absence of LZ4 leaves raw transport usable.
        using Decode = int (*)(const char *, char *, int, int);
        codec_library = dlopen("liblz4.so.1", RTLD_NOW | RTLD_LOCAL);
#ifdef __APPLE__
        if (!codec_library) codec_library = dlopen("liblz4.dylib", RTLD_NOW | RTLD_LOCAL);
#endif
        const auto decode = codec_library ? reinterpret_cast<Decode>(dlsym(codec_library, "LZ4_decompress_safe")) : nullptr;
        auto calibration = calibration_file(argv[2]);
        library = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!library) throw std::runtime_error(dlerror());
        auto register_plugin = reinterpret_cast<k4a_register_plugin_fn>(dlsym(library, K4A_PLUGIN_EXPORTED_FUNCTION));
        if (!register_plugin || !register_plugin(&plugin) || plugin.version.major != K4A_PLUGIN_VERSION
            || !plugin.depth_engine_create_and_initialize || !plugin.depth_engine_get_output_frame_size
            || !plugin.depth_engine_process_frame || !plugin.depth_engine_destroy)
            throw std::runtime_error("Missing or unsupported depth-engine plugin ABI");
        const auto init = plugin.depth_engine_create_and_initialize(&context, calibration.size(), calibration.data(),
            mode.engine, K4A_DEPTH_ENGINE_INPUT_TYPE_16BIT_RAW, nullptr, nullptr, nullptr);
        if (init != K4A_DEPTH_ENGINE_RESULT_SUCCEEDED || !context)
            throw std::runtime_error("Depth engine initialization failed, code " + std::to_string(init));
        const size_t allocation = plugin.depth_engine_get_output_frame_size(context);
        if (allocation < output_bytes || allocation > 32 * 1024 * 1024)
            throw std::runtime_error("Unsupported output buffer size");
        std::array<uint8_t, 40> ready{};
        std::memcpy(ready.data(), "FDY3", 4);
        put32(ready.data()+4, 3);
        put32(ready.data()+8, plugin.version.major);
        put32(ready.data()+12, plugin.version.minor);
        put32(ready.data()+16, plugin.version.patch);
        put32(ready.data()+20, static_cast<uint32_t>(mode.engine));
        put32(ready.data()+24, width);
        put32(ready.data()+28, height);
        put32(ready.data()+32, output_bytes);
        put32(ready.data()+36, decode ? 1 : 0);
        write_exact(reply, ready.data(), ready.size());
        std::vector<uint8_t> raw(raw_bytes), encoded(raw_bytes), shuffled(raw_bytes), processed(allocation);
        std::array<uint8_t, 32> request{};
        while (read_exact(STDIN_FILENO, request.data(), request.size(), true)) {
            if (std::memcmp(request.data(), "FDI2", 4) || u32(request.data()+8) != raw_bytes)
                throw std::runtime_error("Unsupported request or input size");
            const auto encoded_bytes = u32(request.data()+4), encoding = u32(request.data()+28);
            if (!encoded_bytes || encoded_bytes > raw_bytes || (encoding == 0 && encoded_bytes != raw_bytes)
                || (encoding == 1 && !decode) || encoding > 1)
                throw std::runtime_error("Unsupported input encoding or encoded size");
            const auto sequence = u64(request.data()+12);
            const float sensor = f32(request.data()+20), laser = f32(request.data()+24);
            if (!std::isfinite(sensor) || !std::isfinite(laser) || sensor < -50 || sensor > 150 || laser < -50 || laser > 150)
                throw std::runtime_error("Invalid sensor temperatures");
            acknowledge(reply, 1, sequence, encoded_bytes);
            std::cerr << "stream_depth_engine frame=" << sequence << " header_received bytes=" << encoded_bytes << '\n';
            read_exact(STDIN_FILENO, encoding ? encoded.data() : raw.data(), encoded_bytes);
            if (encoding) {
                const auto decoded = decode(reinterpret_cast<const char *>(encoded.data()),
                    reinterpret_cast<char *>(shuffled.data()), encoded_bytes, raw_bytes);
                if (decoded != static_cast<int>(raw_bytes)) throw std::runtime_error("Invalid lossless input block");
                const auto samples = raw_bytes / 2;
                for (uint32_t i = 0; i < samples; ++i) {
                    raw[2 * i] = shuffled[i];
                    raw[2 * i + 1] = shuffled[samples + i];
                }
            }
            acknowledge(reply, 2, sequence, encoded_bytes);
            k4a_depth_engine_input_frame_info_t input{};
            k4a_depth_engine_output_frame_info_t info{};
            input.sensor_temp = sensor;
            input.laser_temp[0] = laser;
            // Bounded stderr retention in the parent distinguishes an engine
            // stall from a Docker input/output transport stall after a timeout.
            std::cerr << "stream_depth_engine frame=" << sequence << " input_received\n";
            const auto start = std::chrono::steady_clock::now();
            const auto code = plugin.depth_engine_process_frame(context, raw.data(), raw.size(),
                K4A_DEPTH_ENGINE_OUTPUT_TYPE_Z_DEPTH, processed.data(), processed.size(), &info, &input);
            const float elapsed = std::chrono::duration<float, std::milli>(std::chrono::steady_clock::now()-start).count();
            std::cerr << "stream_depth_engine frame=" << sequence << " processed code=" << code
                      << " elapsed_ms=" << elapsed << '\n';
            const bool valid = code == K4A_DEPTH_ENGINE_RESULT_SUCCEEDED && info.output_width == width && info.output_height == height;
            std::array<uint8_t, 32> response{};
            std::memcpy(response.data(), "FDO1", 4);
            put32(response.data()+4, valid ? output_bytes : 0);
            put64(response.data()+8, sequence);
            put32(response.data()+16, info.output_width);
            put32(response.data()+20, info.output_height);
            put32(response.data()+24, valid ? 0 : (code ? static_cast<uint32_t>(code) : 0xffffffffu));
            put_float(response.data()+28, elapsed);
            write_exact(reply, response.data(), response.size());
            if (!valid) throw std::runtime_error("Depth processing failed or output dimensions changed");
            write_exact(reply, processed.data(), output_bytes);
            std::cerr << "stream_depth_engine frame=" << sequence << " response_sent\n";
        }
        plugin.depth_engine_destroy(&context);
        dlclose(library);
        if (codec_library) dlclose(codec_library);
        close(reply);
        return 0;
    } catch (const std::exception &e) {
        std::cerr << "stream_depth_engine: " << e.what() << '\n';
        if (context && plugin.depth_engine_destroy) plugin.depth_engine_destroy(&context);
        if (library) dlclose(library);
        if (codec_library) dlclose(codec_library);
        close(reply);
        return 1;
    }
}
