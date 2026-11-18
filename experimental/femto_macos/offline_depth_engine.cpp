// Invoke the published depth-engine plugin ABI on saved inputs, without USB.
// The vendor library is supplied separately from an official SDK checkout.
#include "k4aplugin.h"

#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <dlfcn.h>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace fs = std::filesystem;

static std::vector<uint8_t> read_bounded(const fs::path &path, size_t maximum) {
    std::ifstream file(path, std::ios::binary | std::ios::ate);
    const auto size = file.tellg();
    if (!file || size <= 0 || static_cast<uint64_t>(size) > maximum)
        throw std::runtime_error("Input missing, empty, or larger than allowed");
    std::vector<uint8_t> result(static_cast<size_t>(size));
    file.seekg(0);
    if (!file.read(reinterpret_cast<char *>(result.data()), size))
        throw std::runtime_error("Input read failed");
    return result;
}

static void write_new(const fs::path &path, const uint8_t *data, size_t size) {
    if (fs::exists(path)) throw std::runtime_error("Refusing to replace output");
    std::ofstream file(path, std::ios::binary);
    file.write(reinterpret_cast<const char *>(data), size);
    if (!file) throw std::runtime_error("Output write failed");
}

int main(int argc, char **argv) {
    // TSV rows: basename sensor_temperature_C laser_temperature_C.
    // Every basename identifies a preprocessed nine-capture uint16 input file.
    if (argc != 5 && argc != 6) {
        std::cerr << "Usage: offline_depth_engine LIBRARY INPUT_DIR OUTPUT_DIR z|radial [nfov|wfov-binned]\n";
        return 2;
    }
    void *library = nullptr;
    k4a_plugin_t plugin{};
    k4a_depth_engine_context_t *context = nullptr;
    try {
        const fs::path input(argv[2]), output(argv[3]);
        const std::string kind(argv[4]);
        const std::string mode(argc == 6 ? argv[5] : "nfov");
        if (mode != "nfov" && mode != "wfov-binned") throw std::runtime_error("Unsupported depth mode");
        const uint32_t width = mode == "nfov" ? 640 : 512;
        const uint32_t height = mode == "nfov" ? 576 : 512;
        const auto engine_mode = mode == "nfov" ? K4A_DEPTH_ENGINE_MODE_LT_NATIVE : K4A_DEPTH_ENGINE_MODE_QUARTER_MEGA_PIXEL;
        if (kind != "z" && kind != "radial") throw std::runtime_error("Unsupported output type");
        if (fs::exists(output)) throw std::runtime_error("Output directory must be new");
        if (!fs::create_directory(output)) throw std::runtime_error("Cannot create output directory");
        auto calibration = read_bounded(input / "calibration.bin", 8 * 1024 * 1024);
        library = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
        if (!library) throw std::runtime_error(dlerror());
        auto registration = reinterpret_cast<k4a_register_plugin_fn>(dlsym(library, K4A_PLUGIN_EXPORTED_FUNCTION));
        if (!registration || !registration(&plugin)) throw std::runtime_error("Plugin registration failed");
        if (plugin.version.major != K4A_PLUGIN_VERSION || !plugin.depth_engine_create_and_initialize
            || !plugin.depth_engine_process_frame || !plugin.depth_engine_get_output_frame_size || !plugin.depth_engine_destroy)
            throw std::runtime_error("Unsupported or incomplete plugin ABI");
        std::cout << "{\"stage\":\"plugin\",\"version\":[" << plugin.version.major << ','
                  << plugin.version.minor << ',' << plugin.version.patch << "]}" << std::endl;
        auto start = std::chrono::steady_clock::now();
        auto code = plugin.depth_engine_create_and_initialize(&context, calibration.size(), calibration.data(),
            engine_mode, K4A_DEPTH_ENGINE_INPUT_TYPE_16BIT_RAW, nullptr, nullptr, nullptr);
        std::cout << "{\"stage\":\"initialize\",\"code\":" << code << "}" << std::endl;
        if (code != K4A_DEPTH_ENGINE_RESULT_SUCCEEDED || !context) throw std::runtime_error("Engine initialization failed");
        const size_t output_size = plugin.depth_engine_get_output_frame_size(context);
        if (output_size < width * height * 4 || output_size > 32 * 1024 * 1024)
            throw std::runtime_error("Unexpected output buffer size");
        std::cout << "{\"stage\":\"ready\",\"output_bytes\":" << output_size
                  << ",\"initialize_ms\":" << std::chrono::duration<double,std::milli>(std::chrono::steady_clock::now()-start).count()
                  << "}" << std::endl;
        std::ifstream frames(input / "frames.tsv");
        if (!frames) throw std::runtime_error("Frame list missing");
        std::string name, line;
        float sensor, laser;
        size_t count = 0;
        while (std::getline(frames, line)) {
            std::istringstream row(line);
            std::string extra;
            if (!(row >> name >> sensor >> laser) || (row >> extra))
                throw std::runtime_error("Malformed frame-list row");
            if (++count > 120 || name.empty() || name.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") != std::string::npos
                || name == "." || name == ".." || !std::isfinite(sensor) || !std::isfinite(laser)
                || sensor < -50 || sensor > 150 || laser < -50 || laser > 150)
                throw std::runtime_error("Invalid frame name, temperature, or count");
            auto raw = read_bounded(input / name, width * height * 2 * 9);
            if (raw.size() != width * height * 2 * 9) throw std::runtime_error("Prepared frame has wrong length");
            std::vector<uint8_t> processed(output_size, 0);
            k4a_depth_engine_input_frame_info_t input_info{};
            input_info.sensor_temp = sensor;
            input_info.laser_temp[0] = laser;
            k4a_depth_engine_output_frame_info_t output_info{};
            start = std::chrono::steady_clock::now();
            code = plugin.depth_engine_process_frame(context, raw.data(), raw.size(),
                kind == "z" ? K4A_DEPTH_ENGINE_OUTPUT_TYPE_Z_DEPTH : K4A_DEPTH_ENGINE_OUTPUT_TYPE_RADIAL_DEPTH,
                processed.data(), processed.size(), &output_info, &input_info);
            const double ms = std::chrono::duration<double,std::milli>(std::chrono::steady_clock::now()-start).count();
            std::cout << "{\"stage\":\"process\",\"frame\":\"" << name << "\",\"code\":" << code
                      << ",\"width\":" << output_info.output_width << ",\"height\":" << output_info.output_height
                      << ",\"process_ms\":" << ms << "}" << std::endl;
            if (code != K4A_DEPTH_ENGINE_RESULT_SUCCEEDED || output_info.output_width != width || output_info.output_height != height)
                throw std::runtime_error("Engine processing failed or returned an unexpected image size");
            const size_t bytes = static_cast<size_t>(output_info.output_width) * output_info.output_height * 2;
            write_new(output / (name + "." + kind + ".u16"), processed.data(), bytes);
            write_new(output / (name + ".ab.u16"), processed.data() + bytes, bytes);
        }
        if (!frames.eof() || count == 0) throw std::runtime_error("Frame list empty or malformed");
        plugin.depth_engine_destroy(&context);
        dlclose(library);
        std::cout << "{\"stage\":\"complete\",\"frames\":" << count << "}" << std::endl;
        return 0;
    } catch (const std::exception &e) {
        std::cerr << "offline_depth_engine: " << e.what() << '\n';
        if (context && plugin.depth_engine_destroy) plugin.depth_engine_destroy(&context);
        if (library) dlclose(library);
        return 1;
    }
}
