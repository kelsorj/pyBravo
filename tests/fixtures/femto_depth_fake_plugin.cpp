#include "k4aplugin.h"
#include <algorithm>
#include <cstdlib>
#include <cstdio>
#include <fstream>
#include <string>

static bool mode(const char *value) {
    const char *setting = std::getenv("FAKE_DEPTH_PLUGIN_MODE");
    return setting && std::string(setting) == value;
}
static void event(const char *name) {
    if (const char *path = std::getenv("FAKE_DEPTH_LIFECYCLE_LOG"))
        std::ofstream(path, std::ios::app) << name << '\n';
    if (mode("stdout-noise")) std::printf("synthetic plugin: %s\n", name);
}
static k4a_depth_engine_context_t context;
static k4a_depth_engine_result_code_t initialize(
    k4a_depth_engine_context_t **out, size_t calibration_size, void*,
    k4a_depth_engine_mode_t mode_id, k4a_depth_engine_input_type_t format,
    void *camera, k4a_processing_complete_cb_t *callback, void *callback_context) {
    event("initialize");
    if ((mode_id != K4A_DEPTH_ENGINE_MODE_LT_NATIVE && mode_id != K4A_DEPTH_ENGINE_MODE_QUARTER_MEGA_PIXEL)
        || format != K4A_DEPTH_ENGINE_INPUT_TYPE_16BIT_RAW
        || camera || callback || callback_context || calibration_size != 4)
        return static_cast<k4a_depth_engine_result_code_t>(203);
    if (const char *expected = std::getenv("FAKE_DEPTH_EXPECT_MODE")) {
        if (std::to_string(static_cast<int>(mode_id)) != expected)
            return static_cast<k4a_depth_engine_result_code_t>(203);
    }
    context.unused = static_cast<int>(mode_id);
    if (!mode("null-context")) *out = &context;
    return static_cast<k4a_depth_engine_result_code_t>(mode("initialize-error") ? 102 : 0);
}
static size_t output_size(k4a_depth_engine_context_t *ctx) {
    const size_t pixels = ctx->unused == 7 ? 512 * 512 : 640 * 576;
    if (mode("short-output")) return pixels * 4 - 1;
    if (mode("huge-output")) return 32 * 1024 * 1024 + 1;
    return pixels * 4;
}
static k4a_depth_engine_result_code_t process(
    k4a_depth_engine_context_t *ctx, void*, size_t input_size, k4a_depth_engine_output_type_t type,
    void *output, size_t size, k4a_depth_engine_output_frame_info_t *info,
    k4a_depth_engine_input_frame_info_t *temperatures) {
    event("process");
    if (mode("process-error")) return static_cast<k4a_depth_engine_result_code_t>(206);
    const size_t width = ctx->unused == 7 ? 512 : 640;
    const size_t height = ctx->unused == 7 ? 512 : 576;
    const size_t pixels = width * height;
    if (input_size != pixels * 2 * 9 || size != pixels * 4 || !temperatures
        || temperatures->sensor_temp != 30.0f || temperatures->laser_temp[0] != 31.0f
        || temperatures->laser_temp[1] != 0 || temperatures->center_of_exposure_in_ticks != 0)
        return static_cast<k4a_depth_engine_result_code_t>(202);
    info->output_width = mode("wrong-dimensions") ? 320 : width;
    info->output_height = height;
    auto data = static_cast<uint16_t*>(output);
    std::fill(data, data + pixels, type == K4A_DEPTH_ENGINE_OUTPUT_TYPE_Z_DEPTH ? 123 : 456);
    std::fill(data + pixels, data + pixels * 2, 789);
    return K4A_DEPTH_ENGINE_RESULT_SUCCEEDED;
}
static void destroy(k4a_depth_engine_context_t **out) {
    event("destroy");
    *out = nullptr;
    if (const char *path = std::getenv("FAKE_DEPTH_DESTROY_LOG")) std::ofstream(path) << "destroyed";
}
extern "C" bool k4a_register_plugin(k4a_plugin_t *plugin) {
    if (mode("registration-fails")) return false;
    plugin->version = {mode("wrong-version") ? 99u : 2u, 1, 3};
    plugin->depth_engine_create_and_initialize = initialize;
    plugin->depth_engine_process_frame = mode("missing-process") ? nullptr : process;
    plugin->depth_engine_get_output_frame_size = output_size;
    plugin->depth_engine_destroy = destroy;
    return true;
}
