// Synthetic subset used only to exercise the offline adapter with a fake plugin.
// This fixture does not establish compatibility with the vendor binary ABI.
#pragma once
#include <cstddef>
#include <cstdint>
#define K4A_PLUGIN_VERSION 2
#define K4A_PLUGIN_EXPORTED_FUNCTION "k4a_register_plugin"
enum k4a_depth_engine_mode_t {
    K4A_DEPTH_ENGINE_MODE_LT_NATIVE = 4,
    K4A_DEPTH_ENGINE_MODE_QUARTER_MEGA_PIXEL = 7
};
enum k4a_depth_engine_input_type_t { K4A_DEPTH_ENGINE_INPUT_TYPE_16BIT_RAW = 7 };
enum k4a_depth_engine_output_type_t {
    K4A_DEPTH_ENGINE_OUTPUT_TYPE_Z_DEPTH = 0,
    K4A_DEPTH_ENGINE_OUTPUT_TYPE_RADIAL_DEPTH = 1
};
enum k4a_depth_engine_result_code_t { K4A_DEPTH_ENGINE_RESULT_SUCCEEDED = 0 };
struct k4a_depth_engine_context_t { int unused; };
struct k4a_depth_engine_input_frame_info_t {
    float sensor_temp;
    float laser_temp[2];
    uint64_t center_of_exposure_in_ticks;
    uint64_t usb_sof_tick;
};
struct k4a_depth_engine_output_frame_info_t {
    uint16_t output_width, output_height;
    float sensor_temp;
    float laser_temp[2];
    uint64_t center_of_exposure_in_ticks, usb_sof_tick;
};
struct k4a_plugin_version_t { uint32_t major, minor, patch; };
using k4a_processing_complete_cb_t = void(void*, int, void*, void*);
struct k4a_plugin_t {
    k4a_plugin_version_t version;
    k4a_depth_engine_result_code_t (*depth_engine_create_and_initialize)(
        k4a_depth_engine_context_t**, size_t, void*, k4a_depth_engine_mode_t,
        k4a_depth_engine_input_type_t, void*, k4a_processing_complete_cb_t*, void*);
    k4a_depth_engine_result_code_t (*depth_engine_process_frame)(
        k4a_depth_engine_context_t*, void*, size_t, k4a_depth_engine_output_type_t,
        void*, size_t, k4a_depth_engine_output_frame_info_t*, k4a_depth_engine_input_frame_info_t*);
    size_t (*depth_engine_get_output_frame_size)(k4a_depth_engine_context_t*);
    void (*depth_engine_destroy)(k4a_depth_engine_context_t**);
};
using k4a_register_plugin_fn = bool (*)(k4a_plugin_t*);
