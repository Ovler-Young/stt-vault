#include "onnxruntime_c_api.h"

#include <algorithm>
#include <array>
#include <cctype>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <functional>
#include <iomanip>
#include <limits>
#include <mutex>
#include <numeric>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#if defined(__x86_64__) && defined(__GNUC__)
#include <immintrin.h>
#endif

namespace {

constexpr int kSampleRate = 16000;
constexpr int kVadFrameSamples = 512;
constexpr int kVadContextSamples = 64;
constexpr int kVadDefaultMaxFrames = 512;
constexpr double kVadParallelChunkSeconds = 300.0;
constexpr double kVadWarmupSeconds = 10.0;
constexpr int kMaxVadWorkers = 8;

constexpr int kWindowSamples = 400;
constexpr int kShiftSamples = 160;
constexpr int kFftSize = 512;
constexpr int kNumMelBins = 80;
constexpr float kPreemphCoeff = 0.97f;
constexpr double kSegmentDurationSeconds = 1.5;
constexpr double kSegmentShiftSeconds = kSegmentDurationSeconds / 2.5;  // 0.6 s
constexpr int kMaxFbankWorkers = 4;
constexpr size_t kParallelSpeechThresholdSamples = 60 * kSampleRate;

constexpr int kFeatureDim = 80;
constexpr int kEmbeddingDim = 192;
constexpr int kMinTracedFrames = 3;
constexpr int kCpuBatchSize = 4;
constexpr int kMaxCpuIntraOpThreads = 4;

constexpr int kMinSpeakers = 1;
constexpr int kMaxSpeakers = 30;
constexpr double kDefaultPval = 0.012;
constexpr int kDefaultMinPnum = 6;
constexpr int kDefaultMinClusterSize = 4;
constexpr double kDefaultMerCos = 0.875;
constexpr int kDefaultClusterLine = 10;
constexpr size_t kSpectralBytesPerPair = 17;
constexpr size_t kMinChunkEmbeddings = 500;
constexpr double kDefaultClusteringMaxMemoryMb = 512.0;

constexpr double kMergeMaxGapSeconds = 4.0;
constexpr double kMinMergedSegmentSeconds = 0.78;

class AudioFormatError : public std::runtime_error {
  public:
    using std::runtime_error::runtime_error;
};

struct CliOptions {
    std::string wav_path;
    std::string vad_model_path;
    std::string campplus_model_path;
    std::string device = "auto";
    double clustering_max_memory_mb = kDefaultClusteringMaxMemoryMb;
    int vad_workers = 0;
    int cpu_threads = 0;
    int fbank_workers = 0;
};

struct VadSegment {
    double start = 0.0;
    double end = 0.0;
};

struct SpeakerSegment {
    std::string speaker;
    double start = 0.0;
    double end = 0.0;
};

struct TimingStats {
    double vad_time = 0.0;
    double fbank_time = 0.0;
    double embeddings_time = 0.0;
    double clustering_time = 0.0;
    double total_time = 0.0;
};

struct DiarizationPayload {
    bool empty = true;
    std::vector<SpeakerSegment> raw_segments;
    std::vector<SpeakerSegment> merged_segments;
    std::vector<VadSegment> vad;
    std::vector<std::pair<std::string, std::vector<float>>> speaker_centroids;
    TimingStats timing;
};

static int hardware_thread_count() {
    unsigned int hw = std::thread::hardware_concurrency();
    return hw > 0 ? static_cast<int>(hw) : 1;
}

static std::string to_lower_trimmed(const std::string& input) {
    size_t start = 0;
    while (start < input.size() && std::isspace(static_cast<unsigned char>(input[start]))) {
        ++start;
    }
    size_t end = input.size();
    while (end > start && std::isspace(static_cast<unsigned char>(input[end - 1]))) {
        --end;
    }
    std::string out;
    out.reserve(end - start);
    for (size_t i = start; i < end; ++i) {
        out.push_back(static_cast<char>(std::tolower(static_cast<unsigned char>(input[i]))));
    }
    return out;
}

static std::string validate_cpu_device(const std::string& device) {
    std::string req = to_lower_trimmed(device);
    if (req != "auto" && req != "cpu" && req != "cuda" && req != "mps" && req != "coreml") {
        throw std::runtime_error("Unsupported diarization device: '" + device + "'");
    }
    if (req == "cuda") {
        throw std::runtime_error("CUDAExecutionProvider is not available in onnxruntime");
    }
    return "cpu";
}

// ============================================================================
// ONNX Runtime C API RAII helpers
// ============================================================================

struct OrtApiWrapper {
    const OrtApi* api = nullptr;
    OrtEnv* env = nullptr;
    OrtMemoryInfo* mem_info = nullptr;
    OrtAllocator* allocator = nullptr;

    OrtApiWrapper() {
        api = OrtGetApiBase()->GetApi(ORT_API_VERSION);
        if (!api) {
            throw std::runtime_error("Failed to initialize ONNX Runtime C API");
        }
        check(api->CreateEnv(ORT_LOGGING_LEVEL_WARNING, "stt-diarize", &env));
        check(api->CreateCpuMemoryInfo(OrtArenaAllocator, OrtMemTypeDefault, &mem_info));
        check(api->GetAllocatorWithDefaultOptions(&allocator));
    }

    ~OrtApiWrapper() {
        if (mem_info && api) api->ReleaseMemoryInfo(mem_info);
        if (env && api) api->ReleaseEnv(env);
    }

    OrtApiWrapper(const OrtApiWrapper&) = delete;
    OrtApiWrapper& operator=(const OrtApiWrapper&) = delete;

    void check(OrtStatus* status) const {
        if (status != nullptr) {
            std::string msg = api->GetErrorMessage(status);
            api->ReleaseStatus(status);
            throw std::runtime_error("ONNX Runtime error: " + msg);
        }
    }
};

struct OrtValuePtr {
    const OrtApi* api = nullptr;
    OrtValue* ptr = nullptr;

    OrtValuePtr() = default;
    OrtValuePtr(const OrtApi* a, OrtValue* p = nullptr) : api(a), ptr(p) {}
    ~OrtValuePtr() {
        if (ptr && api) api->ReleaseValue(ptr);
    }
    OrtValuePtr(const OrtValuePtr&) = delete;
    OrtValuePtr& operator=(const OrtValuePtr&) = delete;
    OrtValuePtr(OrtValuePtr&& o) noexcept : api(o.api), ptr(o.ptr) { o.ptr = nullptr; }
    OrtValuePtr& operator=(OrtValuePtr&& o) noexcept {
        if (this != &o) {
            if (ptr && api) api->ReleaseValue(ptr);
            api = o.api;
            ptr = o.ptr;
            o.ptr = nullptr;
        }
        return *this;
    }
};

struct OrtSessionHandle {
    const OrtApiWrapper& ort;
    OrtSession* session = nullptr;

    OrtSessionHandle(const OrtApiWrapper& o, const std::string& model_path, int intra_threads)
        : ort(o) {
        OrtSessionOptions* options = nullptr;
        ort.check(ort.api->CreateSessionOptions(&options));
        struct OptionsGuard {
            const OrtApi* api;
            OrtSessionOptions* opts;
            ~OptionsGuard() {
                if (opts) api->ReleaseSessionOptions(opts);
            }
        } guard{ort.api, options};

        ort.check(ort.api->SetInterOpNumThreads(options, 1));
        ort.check(ort.api->SetIntraOpNumThreads(options, intra_threads));
        ort.check(ort.api->SetSessionGraphOptimizationLevel(options, ORT_ENABLE_ALL));
        ort.check(ort.api->CreateSession(ort.env, model_path.c_str(), options, &session));
    }

    ~OrtSessionHandle() {
        if (session) ort.api->ReleaseSession(session);
    }

    OrtSessionHandle(const OrtSessionHandle&) = delete;
    OrtSessionHandle& operator=(const OrtSessionHandle&) = delete;

    std::string input_name(size_t index = 0) const {
        char* raw = nullptr;
        ort.check(ort.api->SessionGetInputName(session, index, ort.allocator, &raw));
        std::string res = raw ? raw : "";
        if (raw) ort.allocator->Free(ort.allocator, raw);
        return res;
    }

    std::string output_name(size_t index = 0) const {
        char* raw = nullptr;
        ort.check(ort.api->SessionGetOutputName(session, index, ort.allocator, &raw));
        std::string res = raw ? raw : "";
        if (raw) ort.allocator->Free(ort.allocator, raw);
        return res;
    }
};

static OrtValuePtr create_float_tensor(const OrtApiWrapper& ort,
                                       float* data,
                                       size_t elem_count,
                                       const int64_t* shape,
                                       size_t shape_len) {
    OrtValue* val = nullptr;
    ort.check(ort.api->CreateTensorWithDataAsOrtValue(
        ort.mem_info,
        data,
        elem_count * sizeof(float),
        shape,
        shape_len,
        ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT,
        &val));
    return OrtValuePtr(ort.api, val);
}

static std::vector<int64_t> get_tensor_shape(const OrtApiWrapper& ort, const OrtValue* value) {
    OrtTensorTypeAndShapeInfo* info = nullptr;
    ort.check(ort.api->GetTensorTypeAndShape(value, &info));
    struct InfoGuard {
        const OrtApi* api;
        OrtTensorTypeAndShapeInfo* p;
        ~InfoGuard() {
            if (p) api->ReleaseTensorTypeAndShapeInfo(p);
        }
    } guard{ort.api, info};
    size_t ndims = 0;
    ort.check(ort.api->GetDimensionsCount(info, &ndims));
    std::vector<int64_t> dims(ndims);
    if (ndims > 0) {
        ort.check(ort.api->GetDimensions(info, dims.data(), ndims));
    }
    return dims;
}

// ============================================================================
// WAV Reader (16 kHz mono 16-bit PCM)
// ============================================================================

static uint16_t read_u16_le(const uint8_t* p) {
    return static_cast<uint16_t>(p[0]) | (static_cast<uint16_t>(p[1]) << 8);
}

static uint32_t read_u32_le(const uint8_t* p) {
    return static_cast<uint32_t>(p[0]) | (static_cast<uint32_t>(p[1]) << 8) |
           (static_cast<uint32_t>(p[2]) << 16) | (static_cast<uint32_t>(p[3]) << 24);
}

static std::vector<float> load_wav_16k_mono(const std::string& wav_path) {
    std::ifstream in(wav_path, std::ios::binary | std::ios::ate);
    if (!in) {
        throw std::runtime_error("Failed to open WAV file: " + wav_path);
    }
    std::streamsize file_size_signed = in.tellg();
    if (file_size_signed < 44) {
        throw AudioFormatError("Audio file must be 16kHz mono 16-bit WAV format. Invalid RIFF header.");
    }
    size_t file_size = static_cast<size_t>(file_size_signed);
    in.seekg(0, std::ios::beg);

    uint8_t riff[12];
    if (!in.read(reinterpret_cast<char*>(riff), 12) ||
        std::memcmp(riff, "RIFF", 4) != 0 || std::memcmp(riff + 8, "WAVE", 4) != 0) {
        throw AudioFormatError("Audio file must be 16kHz mono 16-bit WAV format. Not a WAVE file.");
    }

    bool saw_fmt = false;
    bool saw_data = false;
    uint16_t audio_format = 0;
    uint16_t channels = 0;
    uint32_t sample_rate = 0;
    uint16_t bits_per_sample = 0;
    size_t data_offset = 0;
    size_t data_size = 0;

    size_t pos = 12;
    while (pos + 8 <= file_size) {
        in.seekg(static_cast<std::streamoff>(pos), std::ios::beg);
        uint8_t hdr[8];
        if (!in.read(reinterpret_cast<char*>(hdr), 8)) break;
        uint32_t chunk_size = read_u32_le(hdr + 4);
        size_t payload_pos = pos + 8;

        if (std::memcmp(hdr, "fmt ", 4) == 0) {
            if (chunk_size < 16 || payload_pos + 16 > file_size) {
                throw AudioFormatError("Invalid WAV fmt chunk.");
            }
            uint8_t fmt[16];
            if (!in.read(reinterpret_cast<char*>(fmt), 16)) {
                throw AudioFormatError("Failed to read WAV fmt chunk.");
            }
            audio_format = read_u16_le(fmt);
            channels = read_u16_le(fmt + 2);
            sample_rate = read_u32_le(fmt + 4);
            bits_per_sample = read_u16_le(fmt + 14);
            saw_fmt = true;
        } else if (std::memcmp(hdr, "data", 4) == 0) {
            data_offset = payload_pos;
            data_size = std::min<size_t>(chunk_size, file_size - payload_pos);
            saw_data = true;
            if (saw_fmt) break;
        }

        size_t padded = static_cast<size_t>(chunk_size) + (chunk_size & 1u);
        if (padded > file_size - payload_pos) break;
        pos = payload_pos + padded;
    }

    if (!saw_fmt || !saw_data) {
        throw AudioFormatError("Audio file must be 16kHz mono 16-bit WAV format. Missing chunks.");
    }
    if (audio_format != 1 || channels != 1 || sample_rate != static_cast<uint32_t>(kSampleRate) ||
        bits_per_sample != 16) {
        std::ostringstream oss;
        oss << "Audio file must be 16kHz mono 16-bit WAV format. Current: " << sample_rate << "Hz, "
            << channels << " channel(s), " << bits_per_sample << "-bit";
        throw AudioFormatError(oss.str());
    }

    size_t n_samples = data_size / 2;
    if (n_samples == 0) return {};

    std::vector<int16_t> raw(n_samples);
    in.seekg(static_cast<std::streamoff>(data_offset), std::ios::beg);
    if (!in.read(reinterpret_cast<char*>(raw.data()), static_cast<std::streamsize>(n_samples * 2))) {
        throw std::runtime_error("Failed to read WAV PCM samples");
    }

    std::vector<float> samples(n_samples);
    constexpr float kScale = 1.0f / 32768.0f;
    for (size_t i = 0; i < n_samples; ++i) {
        // Ensure little-endian decoding even on hypothetical big-endian host.
        const auto* b = reinterpret_cast<const uint8_t*>(&raw[i]);
        int16_t s = static_cast<int16_t>(read_u16_le(b));
        samples[i] = static_cast<float>(s) * kScale;
    }
    return samples;
}

// ============================================================================
// Silero Sequence VAD
// ============================================================================

static std::vector<float> run_silero_forward(const OrtApiWrapper& ort,
                                             const OrtSessionHandle& sess,
                                             const float* samples,
                                             size_t sample_count,
                                             int max_frames = kVadDefaultMaxFrames) {
    if (sample_count == 0) return {};
    size_t frame_count = (sample_count + kVadFrameSamples - 1) / kVadFrameSamples;
    std::vector<float> probs(frame_count, 0.0f);

    std::array<float, kVadContextSamples> prev_ctx{};
    std::array<float, 128> h_buf{};
    std::array<float, 128> c_buf{};
    std::vector<float> block_buf(static_cast<size_t>(max_frames) *
                                 (kVadContextSamples + kVadFrameSamples));

    const int64_t state_shape[3] = {1, 1, 128};
    const char* input_names[3] = {"input", "h", "c"};
    const char* output_names[3] = {"speech_probs", "hn", "cn"};

    const size_t row_stride = kVadContextSamples + kVadFrameSamples;

    for (size_t first_frame = 0; first_frame < frame_count;
         first_frame += static_cast<size_t>(max_frames)) {
        size_t block_frames = std::min<size_t>(static_cast<size_t>(max_frames),
                                               frame_count - first_frame);
        std::fill_n(block_buf.data(), block_frames * row_stride, 0.0f);

        for (size_t r = 0; r < block_frames; ++r) {
            float* dst_row = block_buf.data() + r * row_stride;
            if (r == 0) {
                std::memcpy(dst_row, prev_ctx.data(), kVadContextSamples * sizeof(float));
            } else {
                const float* prev_frame = block_buf.data() + (r - 1) * row_stride + kVadContextSamples;
                std::memcpy(dst_row,
                            prev_frame + (kVadFrameSamples - kVadContextSamples),
                            kVadContextSamples * sizeof(float));
            }
            size_t s_start = (first_frame + r) * kVadFrameSamples;
            if (s_start < sample_count) {
                size_t copy_n = std::min<size_t>(kVadFrameSamples, sample_count - s_start);
                std::memcpy(dst_row + kVadContextSamples, samples + s_start, copy_n * sizeof(float));
            }
        }
        const float* last_frame = block_buf.data() + (block_frames - 1) * row_stride + kVadContextSamples;
        std::memcpy(prev_ctx.data(),
                    last_frame + (kVadFrameSamples - kVadContextSamples),
                    kVadContextSamples * sizeof(float));

        const int64_t input_shape[2] = {static_cast<int64_t>(block_frames),
                                        static_cast<int64_t>(row_stride)};
        OrtValuePtr in_x = create_float_tensor(ort, block_buf.data(), block_frames * row_stride,
                                               input_shape, 2);
        OrtValuePtr in_h = create_float_tensor(ort, h_buf.data(), h_buf.size(), state_shape, 3);
        OrtValuePtr in_c = create_float_tensor(ort, c_buf.data(), c_buf.size(), state_shape, 3);
        const OrtValue* inputs[3] = {in_x.ptr, in_h.ptr, in_c.ptr};
        OrtValue* raw_outputs[3] = {nullptr, nullptr, nullptr};

        ort.check(ort.api->Run(sess.session, nullptr, input_names, inputs, 3,
                               output_names, 3, raw_outputs));
        OrtValuePtr out_probs(ort.api, raw_outputs[0]);
        OrtValuePtr out_hn(ort.api, raw_outputs[1]);
        OrtValuePtr out_cn(ort.api, raw_outputs[2]);

        float* p_probs = nullptr;
        float* p_hn = nullptr;
        float* p_cn = nullptr;
        ort.check(ort.api->GetTensorMutableData(out_probs.ptr, reinterpret_cast<void**>(&p_probs)));
        ort.check(ort.api->GetTensorMutableData(out_hn.ptr, reinterpret_cast<void**>(&p_hn)));
        ort.check(ort.api->GetTensorMutableData(out_cn.ptr, reinterpret_cast<void**>(&p_cn)));

        std::memcpy(probs.data() + first_frame, p_probs, block_frames * sizeof(float));
        std::memcpy(h_buf.data(), p_hn, 128 * sizeof(float));
        std::memcpy(c_buf.data(), p_cn, 128 * sizeof(float));
    }

    return probs;
}

static std::vector<VadSegment> speech_timestamps_from_probs(
    const std::vector<float>& speech_probs,
    size_t audio_length_samples,
    float threshold = 0.55f,
    int min_speech_duration_ms = 250,
    double max_speech_duration_s = std::numeric_limits<double>::infinity(),
    int min_silence_duration_ms = 100,
    int speech_pad_ms = 30,
    int min_silence_at_max_speech = 98,
    bool use_max_poss_sil_at_max_speech = true) {
    struct RawRange {
        int64_t start = 0;
        int64_t end = 0;
    };

    const int64_t window_size_samples = kVadFrameSamples;
    const double min_speech_samples = static_cast<double>(kSampleRate) * min_speech_duration_ms / 1000.0;
    const double speech_pad_samples = static_cast<double>(kSampleRate) * speech_pad_ms / 1000.0;
    const double max_speech_samples =
        static_cast<double>(kSampleRate) * max_speech_duration_s - window_size_samples -
        2.0 * speech_pad_samples;
    const double min_silence_samples =
        static_cast<double>(kSampleRate) * min_silence_duration_ms / 1000.0;
    const double min_silence_samples_at_max_speech =
        static_cast<double>(kSampleRate) * min_silence_at_max_speech / 1000.0;
    const float neg_threshold = std::max(threshold - 0.15f, 0.01f);

    bool triggered = false;
    std::vector<RawRange> speeches;
    bool has_current = false;
    RawRange current_speech{};
    int64_t temp_end = 0;
    int64_t prev_end = 0;
    int64_t next_start = 0;
    std::vector<std::pair<int64_t, int64_t>> possible_ends;

    for (size_t i = 0; i < speech_probs.size(); ++i) {
        float speech_prob = speech_probs[i];
        int64_t cur_sample = window_size_samples * static_cast<int64_t>(i);

        if (speech_prob >= threshold && temp_end != 0) {
            int64_t sil_dur = cur_sample - temp_end;
            if (static_cast<double>(sil_dur) > min_silence_samples_at_max_speech) {
                possible_ends.emplace_back(temp_end, sil_dur);
            }
            temp_end = 0;
            if (next_start < prev_end) {
                next_start = cur_sample;
            }
        }

        if (speech_prob >= threshold && !triggered) {
            triggered = true;
            current_speech = {cur_sample, 0};
            has_current = true;
            continue;
        }

        if (triggered && static_cast<double>(cur_sample - current_speech.start) > max_speech_samples) {
            if (use_max_poss_sil_at_max_speech && !possible_ends.empty()) {
                auto best = std::max_element(
                    possible_ends.begin(),
                    possible_ends.end(),
                    [](const auto& a, const auto& b) { return a.second < b.second; });
                prev_end = best->first;
                int64_t dur = best->second;
                current_speech.end = prev_end;
                speeches.push_back(current_speech);
                current_speech = {};
                has_current = false;
                next_start = prev_end + dur;
                if (next_start < prev_end + cur_sample) {
                    current_speech.start = next_start;
                    has_current = true;
                } else {
                    triggered = false;
                }
                prev_end = next_start = temp_end = 0;
                possible_ends.clear();
            } else if (prev_end != 0) {
                current_speech.end = prev_end;
                speeches.push_back(current_speech);
                current_speech = {};
                has_current = false;
                if (next_start < prev_end) {
                    triggered = false;
                } else {
                    current_speech.start = next_start;
                    has_current = true;
                }
                prev_end = next_start = temp_end = 0;
                possible_ends.clear();
            } else {
                current_speech.end = cur_sample;
                speeches.push_back(current_speech);
                current_speech = {};
                has_current = false;
                if (temp_end != 0 || speech_prob < neg_threshold) {
                    triggered = false;
                } else {
                    current_speech.start = cur_sample;
                    has_current = true;
                }
                prev_end = next_start = temp_end = 0;
                possible_ends.clear();
                continue;
            }
        }

        if (speech_prob < neg_threshold && triggered) {
            if (temp_end == 0) {
                temp_end = cur_sample;
            }
            int64_t sil_dur_now = cur_sample - temp_end;
            if (!use_max_poss_sil_at_max_speech &&
                static_cast<double>(sil_dur_now) > min_silence_samples_at_max_speech) {
                prev_end = temp_end;
            }
            if (static_cast<double>(sil_dur_now) < min_silence_samples) {
                continue;
            }
            current_speech.end = temp_end;
            if (static_cast<double>(current_speech.end - current_speech.start) > min_speech_samples) {
                speeches.push_back(current_speech);
            }
            current_speech = {};
            has_current = false;
            prev_end = next_start = temp_end = 0;
            triggered = false;
            possible_ends.clear();
            continue;
        }
    }

    const int64_t audio_len = static_cast<int64_t>(audio_length_samples);
    if (has_current && static_cast<double>(audio_len - current_speech.start) > min_speech_samples) {
        current_speech.end = audio_len;
        speeches.push_back(current_speech);
    }

    for (size_t i = 0; i < speeches.size(); ++i) {
        if (i == 0) {
            speeches[i].start = std::max<int64_t>(
                0, static_cast<int64_t>(static_cast<double>(speeches[i].start) - speech_pad_samples));
        }
        if (i + 1 < speeches.size()) {
            int64_t silence_duration = speeches[i + 1].start - speeches[i].end;
            if (static_cast<double>(silence_duration) < 2.0 * speech_pad_samples) {
                int64_t half_sil = static_cast<int64_t>(std::floor(static_cast<double>(silence_duration) / 2.0));
                speeches[i].end += half_sil;
                speeches[i + 1].start = std::max<int64_t>(0, speeches[i + 1].start - half_sil);
            } else {
                speeches[i].end = std::min<int64_t>(
                    audio_len, static_cast<int64_t>(static_cast<double>(speeches[i].end) + speech_pad_samples));
                speeches[i + 1].start = std::max<int64_t>(
                    0, static_cast<int64_t>(static_cast<double>(speeches[i + 1].start) - speech_pad_samples));
            }
        } else {
            speeches[i].end = std::min<int64_t>(
                audio_len, static_cast<int64_t>(static_cast<double>(speeches[i].end) + speech_pad_samples));
        }
    }

    std::vector<VadSegment> out;
    out.reserve(speeches.size());
    for (const auto& s : speeches) {
        out.push_back({static_cast<double>(s.start) / kSampleRate,
                       static_cast<double>(s.end) / kSampleRate});
    }
    return out;
}

static std::vector<VadSegment> detect_vad(const OrtApiWrapper& ort,
                                          const std::string& vad_model_path,
                                          const std::vector<float>& samples,
                                          int vad_workers) {
    if (samples.empty()) return {};
    int workers = vad_workers > 0 ? vad_workers : std::min(kMaxVadWorkers, hardware_thread_count());
    workers = std::max(1, workers);

    const size_t frames = (samples.size() + kVadFrameSamples - 1) / kVadFrameSamples;
    const size_t chunk_frames =
        std::max<size_t>(1, static_cast<size_t>(kVadParallelChunkSeconds * kSampleRate / kVadFrameSamples));
    const size_t warmup_frames =
        static_cast<size_t>(kVadWarmupSeconds * kSampleRate / kVadFrameSamples);
    const size_t chunks = std::min<size_t>(static_cast<size_t>(workers), frames / chunk_frames);

    std::vector<float> all_probs;
    if (chunks < 2) {
        OrtSessionHandle sess(ort, vad_model_path, 1);
        all_probs = run_silero_forward(ort, sess, samples.data(), samples.size());
    } else {
        std::vector<size_t> bounds(chunks + 1);
        for (size_t i = 0; i <= chunks; ++i) {
            bounds[i] = static_cast<size_t>(static_cast<double>(i) * static_cast<double>(frames) /
                                            static_cast<double>(chunks));
        }
        bounds[chunks] = frames;

        std::vector<std::vector<float>> chunk_probs(chunks);
        std::vector<std::exception_ptr> errors(chunks);
        std::vector<std::thread> threads;
        threads.reserve(chunks);
        for (size_t idx = 0; idx < chunks; ++idx) {
            threads.emplace_back([&, idx]() {
                try {
                    OrtSessionHandle sess(ort, vad_model_path, 1);
                    size_t first = bounds[idx];
                    size_t last = bounds[idx + 1];
                    size_t start = first > warmup_frames ? first - warmup_frames : 0;
                    size_t s0 = start * kVadFrameSamples;
                    size_t s1 = std::min(samples.size(), last * kVadFrameSamples);
                    auto probs = run_silero_forward(ort, sess, samples.data() + s0, s1 - s0);
                    size_t keep_offset = first - start;
                    size_t keep_len = last - first;
                    chunk_probs[idx].assign(probs.begin() + static_cast<std::ptrdiff_t>(keep_offset),
                                            probs.begin() + static_cast<std::ptrdiff_t>(keep_offset + keep_len));
                } catch (...) {
                    errors[idx] = std::current_exception();
                }
            });
        }
        for (auto& t : threads) t.join();
        for (const auto& err : errors) {
            if (err) std::rethrow_exception(err);
        }
        all_probs.reserve(frames);
        for (const auto& part : chunk_probs) {
            all_probs.insert(all_probs.end(), part.begin(), part.end());
        }
    }

    return speech_timestamps_from_probs(all_probs, samples.size());
}

// ============================================================================
// Kaldi 80-bin Fbank (deduplicated per VAD region + 512-pt Radix-2 FFT)
// ============================================================================

struct FbankContext {
    static constexpr int kNumFftBins = kFftSize / 2;  // 256 (0..256 = 257 bins; 256 is 0)
    std::array<float, kWindowSamples> povey_window{};
    std::array<float, (kNumFftBins + 1) * kNumMelBins> mel_filterbank{};
    std::array<uint16_t, kFftSize> bit_rev{};
    // Precomputed twiddle tables for stages log2(512) = 9
    std::array<double, kFftSize / 2> tw_cos{};
    std::array<double, kFftSize / 2> tw_sin{};

    FbankContext() {
        constexpr double kTwoPi = 6.283185307179586476925286766559;
        for (int i = 0; i < kWindowSamples; ++i) {
            double hann = 0.5 - 0.5 * std::cos(kTwoPi * i / (kWindowSamples - 1));
            povey_window[i] = static_cast<float>(std::pow(hann, 0.85));
        }

        const double low_freq = 20.0;
        const double high_freq = 0.5 * kSampleRate;
        const double fft_bin_width = static_cast<double>(kSampleRate) / kFftSize;
        const double mel_low = 1127.0 * std::log(1.0 + low_freq / 700.0);
        const double mel_high = 1127.0 * std::log(1.0 + high_freq / 700.0);
        const double mel_delta = (mel_high - mel_low) / (kNumMelBins + 1);

        mel_filterbank.fill(0.0f);
        for (int f = 0; f < kNumFftBins; ++f) {
            double mel = 1127.0 * std::log(1.0 + (f * fft_bin_width) / 700.0);
            for (int b = 0; b < kNumMelBins; ++b) {
                double left = mel_low + b * mel_delta;
                double center = mel_low + (b + 1) * mel_delta;
                double right = mel_low + (b + 2) * mel_delta;
                double up = (mel - left) / (center - left);
                double down = (right - mel) / (right - center);
                double val = std::max(0.0, std::min(up, down));
                mel_filterbank[f * kNumMelBins + b] = static_cast<float>(val);
            }
        }

        for (int i = 0; i < kFftSize; ++i) {
            uint16_t r = 0;
            for (int b = 0; b < 9; ++b) {
                r = static_cast<uint16_t>((r << 1) | ((i >> b) & 1));
            }
            bit_rev[i] = r;
        }
        for (int k = 0; k < kFftSize / 2; ++k) {
            double angle = -kTwoPi * k / kFftSize;
            tw_cos[k] = std::cos(angle);
            tw_sin[k] = std::sin(angle);
        }
    }

    void fft512_power(const float* padded_frame, float* out_power_257) const {
        double re[kFftSize];
        double im[kFftSize];
        for (int i = 0; i < kFftSize; ++i) {
            int j = bit_rev[i];
            re[j] = padded_frame[i];
            im[j] = 0.0;
        }

        for (int len = 2, step = kFftSize / 2; len <= kFftSize; len <<= 1, step >>= 1) {
            int half = len >> 1;
            for (int i = 0; i < kFftSize; i += len) {
                int tw_idx = 0;
                for (int j = 0; j < half; ++j) {
                    double wr = tw_cos[tw_idx];
                    double wi = tw_sin[tw_idx];
                    tw_idx += step;

                    int u = i + j;
                    int v = u + half;
                    double tr = wr * re[v] - wi * im[v];
                    double ti = wr * im[v] + wi * re[v];
                    re[v] = re[u] - tr;
                    im[v] = im[u] - ti;
                    re[u] += tr;
                    im[u] += ti;
                }
            }
        }

        for (int k = 0; k <= kNumFftBins; ++k) {
            float rk = static_cast<float>(re[k]);
            float ik = static_cast<float>(im[k]);
            out_power_257[k] = rk * rk + ik * ik;
        }
    }
};

struct FbankMatrix {
    size_t rows = 0;
    std::vector<float> data;  // rows * kNumMelBins
};

static FbankMatrix compute_kaldi_fbank(const FbankContext& ctx,
                                       const float* samples,
                                       size_t sample_count) {
    if (sample_count == 0) return {};

    std::vector<float> padded_small;
    const float* src = samples;
    size_t n_samples = sample_count;
    if (sample_count < kWindowSamples) {
        padded_small.assign(kWindowSamples, 0.0f);
        std::memcpy(padded_small.data(), samples, sample_count * sizeof(float));
        src = padded_small.data();
        n_samples = kWindowSamples;
    }

    size_t n_frames = 1 + (n_samples - kWindowSamples) / kShiftSamples;
    FbankMatrix out;
    out.rows = n_frames;
    out.data.resize(n_frames * kNumMelBins);

    float frame[kFftSize];
    float power[FbankContext::kNumFftBins + 1];
    float mel_row[kNumMelBins];
    constexpr float kEps = std::numeric_limits<float>::epsilon();

    for (size_t t = 0; t < n_frames; ++t) {
        const float* raw_frame = src + t * kShiftSamples;
        double sum = 0.0;
        for (int j = 0; j < kWindowSamples; ++j) {
            sum += static_cast<double>(raw_frame[j]);
        }
        float mean = static_cast<float>(sum / kWindowSamples);
        for (int j = 0; j < kWindowSamples; ++j) {
            frame[j] = raw_frame[j] - mean;
        }
        // Reverse loop matches NumPy's `frames[:, 1:] -= 0.97 * frames[:, :-1]` before mutation.
        for (int j = kWindowSamples - 1; j >= 1; --j) {
            frame[j] -= kPreemphCoeff * frame[j - 1];
        }
        frame[0] *= (1.0f - kPreemphCoeff);
        for (int j = 0; j < kWindowSamples; ++j) {
            frame[j] *= ctx.povey_window[j];
        }
        std::fill(frame + kWindowSamples, frame + kFftSize, 0.0f);

        ctx.fft512_power(frame, power);

        std::fill_n(mel_row, kNumMelBins, 0.0f);
        // Only bins 0..255 have non-zero filterbank weights.
        for (int f = 0; f < FbankContext::kNumFftBins; ++f) {
            float p = power[f];
            const float* w = &ctx.mel_filterbank[f * kNumMelBins];
            for (int b = 0; b < kNumMelBins; ++b) {
                mel_row[b] += p * w[b];
            }
        }
        float* dst = out.data.data() + t * kNumMelBins;
        for (int b = 0; b < kNumMelBins; ++b) {
            dst[b] = std::log(std::max(mel_row[b], kEps));
        }
    }

    return out;
}

static void generate_subsegments(const std::vector<VadSegment>& vad_segments,
                                 std::vector<VadSegment>& out_subsegments,
                                 std::vector<size_t>& out_region_indices) {
    out_subsegments.clear();
    out_region_indices.clear();
    for (size_t r = 0; r < vad_segments.size(); ++r) {
        double sub_start = vad_segments[r].start;
        double region_end = vad_segments[r].end;
        while (sub_start + kSegmentDurationSeconds < region_end) {
            out_subsegments.push_back({sub_start, sub_start + kSegmentDurationSeconds});
            out_region_indices.push_back(r);
            sub_start += kSegmentShiftSeconds;
        }
        if (sub_start < region_end) {
            sub_start = std::max(0.0, std::min(region_end - kSegmentDurationSeconds, sub_start));
            out_subsegments.push_back({sub_start, region_end});
            out_region_indices.push_back(r);
        }
    }
}

static std::vector<FbankMatrix> extract_subsegment_fbanks(const FbankContext& ctx,
                                                          const std::vector<float>& samples,
                                                          const std::vector<VadSegment>& vad_segments,
                                                          const std::vector<VadSegment>& subsegments,
                                                          const std::vector<size_t>& region_indices,
                                                          int fbank_workers) {
    if (subsegments.empty()) return {};

    std::vector<size_t> unique_regions;
    std::vector<uint8_t> seen(vad_segments.size(), 0);
    for (size_t r : region_indices) {
        if (!seen[r]) {
            seen[r] = 1;
            unique_regions.push_back(r);
        }
    }

    struct Bounds {
        size_t s0 = 0;
        size_t s1 = 0;
    };
    std::vector<Bounds> region_bounds(vad_segments.size());
    size_t total_speech_samples = 0;
    for (size_t r : unique_regions) {
        long long rs0 = std::llround(vad_segments[r].start * kSampleRate);
        long long rs1 = std::llround(vad_segments[r].end * kSampleRate);
        size_t s0 = static_cast<size_t>(std::clamp<long long>(rs0, 0, static_cast<long long>(samples.size())));
        size_t s1 = static_cast<size_t>(std::clamp<long long>(rs1, static_cast<long long>(s0), static_cast<long long>(samples.size())));
        region_bounds[r] = {s0, s1};
        total_speech_samples += (s1 - s0);
    }

    int worker_count =
        fbank_workers > 0 ? fbank_workers : std::min(kMaxFbankWorkers, hardware_thread_count());
    worker_count = std::max(1, worker_count);

    std::vector<FbankMatrix> region_fbanks(vad_segments.size());
    if (worker_count > 1 && unique_regions.size() > 1 &&
        total_speech_samples >= kParallelSpeechThresholdSamples) {
        size_t num_threads = std::min<size_t>(static_cast<size_t>(worker_count), unique_regions.size());
        std::vector<std::thread> threads;
        threads.reserve(num_threads);
        for (size_t tid = 0; tid < num_threads; ++tid) {
            threads.emplace_back([&, tid, num_threads]() {
                for (size_t idx = tid; idx < unique_regions.size(); idx += num_threads) {
                    size_t r = unique_regions[idx];
                    Bounds b = region_bounds[r];
                    region_fbanks[r] = compute_kaldi_fbank(ctx, samples.data() + b.s0, b.s1 - b.s0);
                }
            });
        }
        for (auto& t : threads) t.join();
    } else {
        for (size_t r : unique_regions) {
            Bounds b = region_bounds[r];
            region_fbanks[r] = compute_kaldi_fbank(ctx, samples.data() + b.s0, b.s1 - b.s0);
        }
    }

    std::vector<FbankMatrix> results(subsegments.size());
    for (size_t i = 0; i < subsegments.size(); ++i) {
        long long sub0 = std::llround(subsegments[i].start * kSampleRate);
        long long sub1 = std::llround(subsegments[i].end * kSampleRate);
        size_t s0 = static_cast<size_t>(std::clamp<long long>(sub0, 0, static_cast<long long>(samples.size())));
        size_t s1 = static_cast<size_t>(std::clamp<long long>(sub1, static_cast<long long>(s0), static_cast<long long>(samples.size())));
        size_t len = s1 - s0;
        if (len == 0) continue;

        size_t r = region_indices[i];
        size_t rs0 = region_bounds[r].s0;
        const auto& rfb = region_fbanks[r];
        size_t n_frames = 1 + (std::max<size_t>(kWindowSamples, len) - kWindowSamples) / kShiftSamples;

        FbankMatrix fb;
        if (len >= kWindowSamples && s0 >= rs0 && (s0 - rs0) % kShiftSamples == 0) {
            size_t f0 = (s0 - rs0) / kShiftSamples;
            if (f0 + n_frames <= rfb.rows) {
                fb.rows = n_frames;
                fb.data.assign(
                    rfb.data.begin() + static_cast<std::ptrdiff_t>(f0 * kNumMelBins),
                    rfb.data.begin() + static_cast<std::ptrdiff_t>((f0 + n_frames) * kNumMelBins));
            } else {
                fb = compute_kaldi_fbank(ctx, samples.data() + s0, len);
            }
        } else {
            fb = compute_kaldi_fbank(ctx, samples.data() + s0, len);
        }

        if (fb.rows > 0) {
            double col_mean[kNumMelBins] = {};
            for (size_t row = 0; row < fb.rows; ++row) {
                const float* p = fb.data.data() + row * kNumMelBins;
                for (int b = 0; b < kNumMelBins; ++b) {
                    col_mean[b] += static_cast<double>(p[b]);
                }
            }
            float means[kNumMelBins];
            double inv = 1.0 / static_cast<double>(fb.rows);
            for (int b = 0; b < kNumMelBins; ++b) {
                means[b] = static_cast<float>(col_mean[b] * inv);
            }
            for (size_t row = 0; row < fb.rows; ++row) {
                float* p = fb.data.data() + row * kNumMelBins;
                for (int b = 0; b < kNumMelBins; ++b) {
                    p[b] -= means[b];
                }
            }
        }
        results[i] = std::move(fb);
    }

    return results;
}

// ============================================================================
// CAM++ Embeddings
// ============================================================================

static std::vector<float> extract_campplus_embeddings(const OrtApiWrapper& ort,
                                                      const std::string& model_path,
                                                      const std::vector<FbankMatrix>& fbanks,
                                                      int cpu_threads) {
    if (fbanks.empty()) return {};

    int threads =
        cpu_threads > 0 ? cpu_threads : std::min(kMaxCpuIntraOpThreads, hardware_thread_count());
    threads = std::max(1, threads);
    OrtSessionHandle sess(ort, model_path, threads);
    std::string in_name = sess.input_name(0);
    if (in_name.empty()) in_name = "x";
    std::string out_name = sess.output_name(0);
    if (out_name.empty()) out_name = "embedding";

    const char* input_names[1] = {in_name.c_str()};
    const char* output_names[1] = {out_name.c_str()};

    std::vector<FbankMatrix> prepared(fbanks.size());
    for (size_t i = 0; i < fbanks.size(); ++i) {
        if (fbanks[i].rows == 0) {
            prepared[i].rows = kMinTracedFrames;
            prepared[i].data.assign(static_cast<size_t>(kMinTracedFrames) * kFeatureDim, 0.0f);
        } else if (fbanks[i].rows < static_cast<size_t>(kMinTracedFrames)) {
            prepared[i].rows = kMinTracedFrames;
            prepared[i].data.resize(static_cast<size_t>(kMinTracedFrames) * kFeatureDim);
            std::memcpy(prepared[i].data.data(), fbanks[i].data.data(),
                        fbanks[i].rows * kFeatureDim * sizeof(float));
            const float* last_row = fbanks[i].data.data() + (fbanks[i].rows - 1) * kFeatureDim;
            for (size_t r = fbanks[i].rows; r < static_cast<size_t>(kMinTracedFrames); ++r) {
                std::memcpy(prepared[i].data.data() + r * kFeatureDim, last_row,
                            kFeatureDim * sizeof(float));
            }
        } else {
            prepared[i] = fbanks[i];
        }
    }

    std::vector<size_t> order(prepared.size());
    std::iota(order.begin(), order.end(), 0);
    std::stable_sort(order.begin(), order.end(),
                     [&](size_t a, size_t b) { return prepared[a].rows < prepared[b].rows; });

    std::vector<float> output(prepared.size() * kEmbeddingDim);
    std::vector<float> batch_buf;

    for (size_t start = 0; start < order.size(); start += kCpuBatchSize) {
        size_t batch_len = std::min<size_t>(kCpuBatchSize, order.size() - start);
        size_t max_frames = 0;
        for (size_t b = 0; b < batch_len; ++b) {
            max_frames = std::max(max_frames, prepared[order[start + b]].rows);
        }

        size_t plane_stride = max_frames * kFeatureDim;
        batch_buf.assign(batch_len * plane_stride, 0.0f);
        for (size_t b = 0; b < batch_len; ++b) {
            const auto& fb = prepared[order[start + b]];
            std::memcpy(batch_buf.data() + b * plane_stride, fb.data.data(),
                        fb.rows * kFeatureDim * sizeof(float));
        }

        const int64_t in_shape[3] = {static_cast<int64_t>(batch_len),
                                     static_cast<int64_t>(max_frames),
                                     kFeatureDim};
        OrtValuePtr in_tensor =
            create_float_tensor(ort, batch_buf.data(), batch_buf.size(), in_shape, 3);
        const OrtValue* inputs[1] = {in_tensor.ptr};
        OrtValue* raw_out[1] = {nullptr};
        ort.check(ort.api->Run(sess.session, nullptr, input_names, inputs, 1,
                               output_names, 1, raw_out));
        OrtValuePtr out_tensor(ort.api, raw_out[0]);

        auto out_dims = get_tensor_shape(ort, out_tensor.ptr);
        if (out_dims.size() != 2 || out_dims[0] != static_cast<int64_t>(batch_len) ||
            out_dims[1] != kEmbeddingDim) {
            throw std::runtime_error("Unexpected CAM++ embedding output shape");
        }
        float* raw = nullptr;
        ort.check(ort.api->GetTensorMutableData(out_tensor.ptr, reinterpret_cast<void**>(&raw)));

        for (size_t b = 0; b < batch_len; ++b) {
            const float* src_row = raw + b * kEmbeddingDim;
            float* dst_row = output.data() + order[start + b] * kEmbeddingDim;
            for (int d = 0; d < kEmbeddingDim; ++d) {
                // Match Senko DenseLayer trailing ReLU after sherpa-onnx BatchNorm1d.
                float v = std::max(src_row[d], 0.0f);
                if (!std::isfinite(v)) {
                    throw std::runtime_error("Non-finite CAM++ speaker embeddings produced");
                }
                dst_row[d] = v;
            }
        }
    }

    return output;
}

// ============================================================================
// Spectral Clustering & Partial Symmetric Eigensolver
// ============================================================================

// Persistent thread pool for repeated row-parallel linear algebra kernels without pthread churn.
class LinearAlgebraPool {
  public:
    explicit LinearAlgebraPool(int threads) : n_workers_(std::max(1, threads) - 1) {
        if (n_workers_ <= 0) return;
        workers_.reserve(static_cast<size_t>(n_workers_));
        for (int tid = 0; tid < n_workers_; ++tid) {
            workers_.emplace_back([this, tid]() { worker_loop(tid); });
        }
    }

    ~LinearAlgebraPool() {
        if (n_workers_ <= 0) return;
        {
            std::lock_guard<std::mutex> lock(mu_);
            stop_ = true;
            ++gen_;
        }
        cv_start_.notify_all();
        for (auto& w : workers_) w.join();
    }

    int thread_count() const { return n_workers_ + 1; }

    template <typename Fn>
    void parallel_for_threads(int active_threads, Fn&& fn) {
        int nt = std::clamp(active_threads, 1, n_workers_ + 1);
        if (nt <= 1) {
            fn(0, 1);
            return;
        }
        std::function<void(int, int)> task = std::forward<Fn>(fn);
        {
            std::lock_guard<std::mutex> lock(mu_);
            task_ = &task;
            active_workers_ = nt - 1;
            remaining_ = active_workers_;
            ++gen_;
        }
        cv_start_.notify_all();
        task(0, nt);
        std::unique_lock<std::mutex> lock(mu_);
        cv_done_.wait(lock, [this]() { return remaining_ == 0; });
        task_ = nullptr;
    }

  private:
    void worker_loop(int tid) {
        uint64_t seen_gen = 0;
        while (true) {
            std::function<void(int, int)>* local_task = nullptr;
            int nt = 1;
            {
                std::unique_lock<std::mutex> lock(mu_);
                cv_start_.wait(lock, [this, seen_gen]() { return gen_ != seen_gen; });
                seen_gen = gen_;
                if (stop_) return;
                if (tid >= active_workers_) {
                    continue;
                }
                local_task = task_;
                nt = active_workers_ + 1;
            }
            (*local_task)(tid + 1, nt);
            std::lock_guard<std::mutex> lock(mu_);
            if (--remaining_ == 0) {
                cv_done_.notify_one();
            }
        }
    }

    int n_workers_ = 0;
    std::vector<std::thread> workers_;
    std::mutex mu_;
    std::condition_variable cv_start_;
    std::condition_variable cv_done_;
    uint64_t gen_ = 0;
    bool stop_ = false;
    int active_workers_ = 0;
    int remaining_ = 0;
    std::function<void(int, int)>* task_ = nullptr;
};

#if defined(__x86_64__) && defined(__GNUC__)
static bool cpu_supports_avx2_fma() {
    static const bool supported =
        __builtin_cpu_supports("avx2") && __builtin_cpu_supports("fma");
    return supported;
}

__attribute__((target("avx2,fma")))
static double dot_f64_avx2(const double* a, const double* b, size_t n) {
    __m256d acc0 = _mm256_setzero_pd();
    __m256d acc1 = _mm256_setzero_pd();
    size_t i = 0;
    for (; i + 8 <= n; i += 8) {
        acc0 = _mm256_fmadd_pd(_mm256_loadu_pd(a + i), _mm256_loadu_pd(b + i), acc0);
        acc1 = _mm256_fmadd_pd(_mm256_loadu_pd(a + i + 4), _mm256_loadu_pd(b + i + 4), acc1);
    }
    acc0 = _mm256_add_pd(acc0, acc1);
    for (; i + 4 <= n; i += 4) {
        acc0 = _mm256_fmadd_pd(_mm256_loadu_pd(a + i), _mm256_loadu_pd(b + i), acc0);
    }
    double buf[4];
    _mm256_storeu_pd(buf, acc0);
    double s = (buf[0] + buf[1]) + (buf[2] + buf[3]);
    for (; i < n; ++i) s += a[i] * b[i];
    return s;
}

__attribute__((target("avx2,fma")))
static float dot_f32_avx2(const float* a, const float* b, size_t n) {
    __m256 acc0 = _mm256_setzero_ps();
    __m256 acc1 = _mm256_setzero_ps();
    size_t i = 0;
    for (; i + 16 <= n; i += 16) {
        acc0 = _mm256_fmadd_ps(_mm256_loadu_ps(a + i), _mm256_loadu_ps(b + i), acc0);
        acc1 = _mm256_fmadd_ps(_mm256_loadu_ps(a + i + 8), _mm256_loadu_ps(b + i + 8), acc1);
    }
    acc0 = _mm256_add_ps(acc0, acc1);
    for (; i + 8 <= n; i += 8) {
        acc0 = _mm256_fmadd_ps(_mm256_loadu_ps(a + i), _mm256_loadu_ps(b + i), acc0);
    }
    float buf[8];
    _mm256_storeu_ps(buf, acc0);
    float s = ((buf[0] + buf[1]) + (buf[2] + buf[3])) +
              ((buf[4] + buf[5]) + (buf[6] + buf[7]));
    for (; i < n; ++i) s += a[i] * b[i];
    return s;
}

__attribute__((target("avx2,fma")))
static void matvec4_f32_avx2(const float* S, size_t stride, const float* v, size_t len,
                             float* y_out, size_t r_begin, size_t r_end) {
    size_t r = r_begin;
    for (; r + 4 <= r_end; r += 4) {
        const float* r0 = S + r * stride;
        const float* r1 = r0 + stride;
        const float* r2 = r1 + stride;
        const float* r3 = r2 + stride;
        __m256 a0 = _mm256_setzero_ps();
        __m256 a1 = _mm256_setzero_ps();
        __m256 a2 = _mm256_setzero_ps();
        __m256 a3 = _mm256_setzero_ps();
        size_t j = 0;
        for (; j + 8 <= len; j += 8) {
            __m256 vj = _mm256_loadu_ps(v + j);
            a0 = _mm256_fmadd_ps(_mm256_loadu_ps(r0 + j), vj, a0);
            a1 = _mm256_fmadd_ps(_mm256_loadu_ps(r1 + j), vj, a1);
            a2 = _mm256_fmadd_ps(_mm256_loadu_ps(r2 + j), vj, a2);
            a3 = _mm256_fmadd_ps(_mm256_loadu_ps(r3 + j), vj, a3);
        }
        float b0[8], b1[8], b2[8], b3[8];
        _mm256_storeu_ps(b0, a0);
        _mm256_storeu_ps(b1, a1);
        _mm256_storeu_ps(b2, a2);
        _mm256_storeu_ps(b3, a3);
        float s0 = ((b0[0] + b0[1]) + (b0[2] + b0[3])) + ((b0[4] + b0[5]) + (b0[6] + b0[7]));
        float s1 = ((b1[0] + b1[1]) + (b1[2] + b1[3])) + ((b1[4] + b1[5]) + (b1[6] + b1[7]));
        float s2 = ((b2[0] + b2[1]) + (b2[2] + b2[3])) + ((b2[4] + b2[5]) + (b2[6] + b2[7]));
        float s3 = ((b3[0] + b3[1]) + (b3[2] + b3[3])) + ((b3[4] + b3[5]) + (b3[6] + b3[7]));
        for (; j < len; ++j) {
            float vj = v[j];
            s0 += r0[j] * vj;
            s1 += r1[j] * vj;
            s2 += r2[j] * vj;
            s3 += r3[j] * vj;
        }
        y_out[r] = s0;
        y_out[r + 1] = s1;
        y_out[r + 2] = s2;
        y_out[r + 3] = s3;
    }
    for (; r < r_end; ++r) {
        y_out[r] = dot_f32_avx2(S + r * stride, v, len);
    }
}

__attribute__((target("avx2,fma")))
static void syr2k_subblock_f32_avx2(float* A,
                                    size_t n,
                                    const float* V,
                                    const float* W,
                                    size_t b,
                                    size_t r0,
                                    size_t r1,
                                    size_t base_col) {
    for (size_t r = r0; r < r1; ++r) {
        float* row_A = A + r * n;
        const float* vr = V + r * b;
        const float* wr = W + r * b;
        size_t c = base_col;
        for (; c + 3 < r; c += 4) {
            const float* vc0 = V + c * b;
            const float* vc1 = vc0 + b;
            const float* vc2 = vc1 + b;
            const float* vc3 = vc2 + b;
            const float* wc0 = W + c * b;
            const float* wc1 = wc0 + b;
            const float* wc2 = wc1 + b;
            const float* wc3 = wc2 + b;

            __m256 s0 = _mm256_setzero_ps();
            __m256 s1 = _mm256_setzero_ps();
            __m256 s2 = _mm256_setzero_ps();
            __m256 s3 = _mm256_setzero_ps();
            size_t t = 0;
            for (; t + 8 <= b; t += 8) {
                __m256 vr_v = _mm256_loadu_ps(vr + t);
                __m256 wr_v = _mm256_loadu_ps(wr + t);
                s0 = _mm256_fmadd_ps(vr_v, _mm256_loadu_ps(wc0 + t), s0);
                s0 = _mm256_fmadd_ps(wr_v, _mm256_loadu_ps(vc0 + t), s0);
                s1 = _mm256_fmadd_ps(vr_v, _mm256_loadu_ps(wc1 + t), s1);
                s1 = _mm256_fmadd_ps(wr_v, _mm256_loadu_ps(vc1 + t), s1);
                s2 = _mm256_fmadd_ps(vr_v, _mm256_loadu_ps(wc2 + t), s2);
                s2 = _mm256_fmadd_ps(wr_v, _mm256_loadu_ps(vc2 + t), s2);
                s3 = _mm256_fmadd_ps(vr_v, _mm256_loadu_ps(wc3 + t), s3);
                s3 = _mm256_fmadd_ps(wr_v, _mm256_loadu_ps(vc3 + t), s3);
            }
            float buf[8];
            float tail0 = 0.0f, tail1 = 0.0f, tail2 = 0.0f, tail3 = 0.0f;
            for (; t < b; ++t) {
                tail0 += vr[t] * wc0[t] + wr[t] * vc0[t];
                tail1 += vr[t] * wc1[t] + wr[t] * vc1[t];
                tail2 += vr[t] * wc2[t] + wr[t] * vc2[t];
                tail3 += vr[t] * wc3[t] + wr[t] * vc3[t];
            }
            _mm256_storeu_ps(buf, s0);
            row_A[c] -= ((buf[0] + buf[1]) + (buf[2] + buf[3])) +
                        ((buf[4] + buf[5]) + (buf[6] + buf[7])) + tail0;
            _mm256_storeu_ps(buf, s1);
            row_A[c + 1] -= ((buf[0] + buf[1]) + (buf[2] + buf[3])) +
                            ((buf[4] + buf[5]) + (buf[6] + buf[7])) + tail1;
            _mm256_storeu_ps(buf, s2);
            row_A[c + 2] -= ((buf[0] + buf[1]) + (buf[2] + buf[3])) +
                            ((buf[4] + buf[5]) + (buf[6] + buf[7])) + tail2;
            _mm256_storeu_ps(buf, s3);
            row_A[c + 3] -= ((buf[0] + buf[1]) + (buf[2] + buf[3])) +
                            ((buf[4] + buf[5]) + (buf[6] + buf[7])) + tail3;
        }
        for (; c <= r; ++c) {
            const float* vc = V + c * b;
            const float* wc = W + c * b;
            __m256 s = _mm256_setzero_ps();
            size_t t = 0;
            for (; t + 8 <= b; t += 8) {
                s = _mm256_fmadd_ps(_mm256_loadu_ps(vr + t), _mm256_loadu_ps(wc + t), s);
                s = _mm256_fmadd_ps(_mm256_loadu_ps(wr + t), _mm256_loadu_ps(vc + t), s);
            }
            float buf[8];
            _mm256_storeu_ps(buf, s);
            float tail = 0.0f;
            for (; t < b; ++t) tail += vr[t] * wc[t] + wr[t] * vc[t];
            row_A[c] -= ((buf[0] + buf[1]) + (buf[2] + buf[3])) +
                        ((buf[4] + buf[5]) + (buf[6] + buf[7])) + tail;
        }
    }
}
#endif

static double dot_f64(const double* a, const double* b, size_t n) {
#if defined(__x86_64__) && defined(__GNUC__)
    if (cpu_supports_avx2_fma()) return dot_f64_avx2(a, b, n);
#endif
    double s = 0.0;
    for (size_t i = 0; i < n; ++i) s += a[i] * b[i];
    return s;
}

static float dot_f32(const float* a, const float* b, size_t n) {
#if defined(__x86_64__) && defined(__GNUC__)
    if (cpu_supports_avx2_fma()) return dot_f32_avx2(a, b, n);
#endif
    float s = 0.0f;
    for (size_t i = 0; i < n; ++i) s += a[i] * b[i];
    return s;
}

static void matvec_f32_rows(const float* S, size_t stride, const float* v, size_t len,
                            float* y_out, size_t r_begin, size_t r_end) {
#if defined(__x86_64__) && defined(__GNUC__)
    if (cpu_supports_avx2_fma()) {
        matvec4_f32_avx2(S, stride, v, len, y_out, r_begin, r_end);
        return;
    }
#endif
    for (size_t r = r_begin; r < r_end; ++r) {
        y_out[r] = dot_f32(S + r * stride, v, len);
    }
}

static void syr2k_subblock_f32(float* A,
                               size_t n,
                               const float* V,
                               const float* W,
                               size_t b,
                               size_t r0,
                               size_t r1,
                               size_t base_col) {
#if defined(__x86_64__) && defined(__GNUC__)
    if (cpu_supports_avx2_fma()) {
        syr2k_subblock_f32_avx2(A, n, V, W, b, r0, r1, base_col);
        return;
    }
#endif
    for (size_t r = r0; r < r1; ++r) {
        float* row_A = A + r * n;
        const float* vr = V + r * b;
        const float* wr = W + r * b;
        for (size_t c = base_col; c <= r; ++c) {
            const float* vc = V + c * b;
            const float* wc = W + c * b;
            float s = 0.0f;
            for (size_t t = 0; t < b; ++t) {
                s += vr[t] * wc[t] + wr[t] * vc[t];
            }
            row_A[c] -= s;
        }
    }
}

// Reduce symmetric row-major float32 matrix A (n x n) in place to double tridiagonal (d, e).
// Householder reflectors are left in lower triangle A[j+2..n-1, j] with taus[j].
static void symmetric_tridiagonalize(std::vector<float>& A,
                                     size_t n,
                                     std::vector<double>& d,
                                     std::vector<double>& e,
                                     std::vector<double>& taus,
                                     int num_threads) {
    d.assign(n, 0.0);
    if (n <= 1) {
        if (n == 1) d[0] = static_cast<double>(A[0]);
        e.clear();
        taus.clear();
        return;
    }
    e.assign(n - 1, 0.0);
    taus.assign(n - 2, 0.0);

    constexpr size_t kBlockSize = 32;
    LinearAlgebraPool pool(num_threads);
    std::vector<float> V;
    std::vector<float> W;
    std::vector<float> y;
    std::vector<float> v_vec(n);
    std::vector<double> p1(kBlockSize, 0.0);
    std::vector<double> p2(kBlockSize, 0.0);

    size_t k = 0;
    while (k + 2 < n) {
        size_t m = n - k;
        size_t b = std::min(kBlockSize, m - 2);
        V.assign(m * b, 0.0f);
        W.assign(m * b, 0.0f);
        y.assign(m, 0.0f);

        for (size_t i = 0; i < b; ++i) {
            if (i > 0) {
                const float* vi_row = V.data() + i * b;
                const float* wi_row = W.data() + i * b;
                for (size_t r = i; r < m; ++r) {
                    const float* vr = V.data() + r * b;
                    const float* wr = W.data() + r * b;
                    double corr = 0.0;
                    for (size_t t = 0; t < i; ++t) {
                        corr += static_cast<double>(vr[t]) * wi_row[t] +
                                static_cast<double>(wr[t]) * vi_row[t];
                    }
                    A[(k + r) * n + (k + i)] -= static_cast<float>(corr);
                }
            }

            d[k + i] = static_cast<double>(A[(k + i) * n + (k + i)]);

            size_t len = m - i - 1;
            double alpha = static_cast<double>(A[(k + i + 1) * n + (k + i)]);
            double xnorm_sq = 0.0;
            for (size_t r = 1; r < len; ++r) {
                double val = static_cast<double>(A[(k + i + 1 + r) * n + (k + i)]);
                xnorm_sq += val * val;
            }

            double tau = 0.0;
            if (xnorm_sq == 0.0) {
                e[k + i] = alpha;
                taus[k + i] = 0.0;
                for (size_t r = 1; r < len; ++r) {
                    A[(k + i + 1 + r) * n + (k + i)] = 0.0f;
                }
                continue;
            }

            double beta = -std::copysign(std::hypot(alpha, std::sqrt(xnorm_sq)), alpha);
            double inv_denom = 1.0 / (alpha - beta);
            tau = (beta - alpha) / beta;
            e[k + i] = beta;
            taus[k + i] = tau;

            V[(i + 1) * b + i] = 1.0f;
            v_vec[0] = 1.0f;
            for (size_t r = 1; r < len; ++r) {
                float vr = static_cast<float>(
                    static_cast<double>(A[(k + i + 1 + r) * n + (k + i)]) * inv_denom);
                V[(i + 1 + r) * b + i] = vr;
                v_vec[r] = vr;
                A[(k + i + 1 + r) * n + (k + i)] = vr;
            }
            A[(k + i + 1) * n + (k + i)] = static_cast<float>(beta);

            const float* S_sub = A.data() + (k + i + 1) * n + (k + i + 1);
            float* y_sub = y.data() + (i + 1);
            if (pool.thread_count() > 1 && len >= 384) {
                int nt = std::min<int>(pool.thread_count(), static_cast<int>(len / 128));
                pool.parallel_for_threads(nt, [&](int tid, int active_nt) {
                    size_t rb = (len * static_cast<size_t>(tid)) / static_cast<size_t>(active_nt);
                    size_t re = (len * static_cast<size_t>(tid + 1)) / static_cast<size_t>(active_nt);
                    matvec_f32_rows(S_sub, n, v_vec.data(), len, y_sub, rb, re);
                });
            } else {
                matvec_f32_rows(S_sub, n, v_vec.data(), len, y_sub, 0, len);
            }

            if (i > 0) {
                std::fill_n(p1.data(), i, 0.0);
                std::fill_n(p2.data(), i, 0.0);
                for (size_t j = 0; j < len; ++j) {
                    double vj = static_cast<double>(v_vec[j]);
                    const float* wj = W.data() + (i + 1 + j) * b;
                    const float* vvj = V.data() + (i + 1 + j) * b;
                    for (size_t t = 0; t < i; ++t) {
                        p1[t] += static_cast<double>(wj[t]) * vj;
                        p2[t] += static_cast<double>(vvj[t]) * vj;
                    }
                }
                for (size_t r = 0; r < len; ++r) {
                    const float* vr = V.data() + (i + 1 + r) * b;
                    const float* wr = W.data() + (i + 1 + r) * b;
                    double corr = 0.0;
                    for (size_t t = 0; t < i; ++t) {
                        corr += static_cast<double>(vr[t]) * p1[t] +
                                static_cast<double>(wr[t]) * p2[t];
                    }
                    y[i + 1 + r] -= static_cast<float>(corr);
                }
            }

            double y_dot_v = 0.0;
            for (size_t r = 0; r < len; ++r) {
                double yr = static_cast<double>(y[i + 1 + r]) * tau;
                y[i + 1 + r] = static_cast<float>(yr);
                y_dot_v += yr * static_cast<double>(v_vec[r]);
            }
            double alpha_dot = 0.5 * tau * y_dot_v;
            for (size_t r = 0; r < len; ++r) {
                W[(i + 1 + r) * b + i] = static_cast<float>(
                    static_cast<double>(y[i + 1 + r]) - alpha_dot * static_cast<double>(v_vec[r]));
            }
        }

        float* A_k = A.data() + k * n + k;
        size_t trail_rows = m - b;
        if (pool.thread_count() > 1 && trail_rows >= 128) {
            std::vector<size_t> row_splits(static_cast<size_t>(pool.thread_count()) + 1);
            row_splits[0] = b;
            row_splits[pool.thread_count()] = m;
            double total_area = static_cast<double>(trail_rows) * static_cast<double>(trail_rows);
            for (int tid = 1; tid < pool.thread_count(); ++tid) {
                double frac = static_cast<double>(tid) / static_cast<double>(pool.thread_count());
                row_splits[tid] =
                    b + static_cast<size_t>(std::round(std::sqrt(frac * total_area)));
                row_splits[tid] = std::clamp(row_splits[tid], row_splits[tid - 1], m);
            }
            pool.parallel_for_threads(pool.thread_count(), [&](int tid, int) {
                size_t rb = row_splits[tid];
                size_t re = row_splits[tid + 1];
                syr2k_subblock_f32(A_k, n, V.data(), W.data(), b, rb, re, b);
            });
        } else {
            syr2k_subblock_f32(A_k, n, V.data(), W.data(), b, b, m, b);
        }

        // Cache-tiled symmetrize of updated lower triangle A[k+b..n-1, k+b..n-1]
        constexpr size_t kTile = 32;
        for (size_t r0 = b; r0 < m; r0 += kTile) {
            size_t r1 = std::min(m, r0 + kTile);
            for (size_t c0 = b; c0 < r1; c0 += kTile) {
                size_t c1 = std::min(r1, c0 + kTile);
                for (size_t r = r0; r < r1; ++r) {
                    size_t col_end = std::min(r, c1);
                    for (size_t c = c0; c < col_end; ++c) {
                        A_k[c * n + r] = A_k[r * n + c];
                    }
                }
            }
        }
        k += b;
    }

    if (k + 2 == n) {
        d[n - 2] = static_cast<double>(A[(n - 2) * n + (n - 2)]);
        e[n - 2] = static_cast<double>(A[(n - 1) * n + (n - 2)]);
        d[n - 1] = static_cast<double>(A[(n - 1) * n + (n - 1)]);
    } else if (k + 1 == n) {
        d[n - 1] = static_cast<double>(A[(n - 1) * n + (n - 1)]);
    }
}

static size_t sturm_count_block(const double* d,
                                const double* e_sq,
                                size_t m,
                                double x,
                                double pivmin) {
    size_t neg = 0;
    double q = d[0] - x;
    if (std::abs(q) < pivmin) q = -pivmin;
    if (q < 0.0) ++neg;
    for (size_t i = 1; i < m; ++i) {
        q = (d[i] - x) - e_sq[i - 1] / q;
        if (std::abs(q) < pivmin) q = -pivmin;
        if (q < 0.0) ++neg;
    }
    return neg;
}

static double bisect_block_eig(const double* d,
                               const double* e_sq,
                               size_t m,
                               size_t target_idx,
                               double lo_bound,
                               double hi_bound,
                               double pivmin,
                               double tol) {
    double lo = lo_bound;
    double hi = hi_bound;
    for (int iter = 0; iter < 80; ++iter) {
        if (hi - lo <= tol + 2.0 * std::numeric_limits<double>::epsilon() *
                             (std::abs(lo) + std::abs(hi))) {
            break;
        }
        double mid = 0.5 * (lo + hi);
        if (sturm_count_block(d, e_sq, m, mid, pivmin) <= target_idx) {
            lo = mid;
        } else {
            hi = mid;
        }
    }
    return 0.5 * (lo + hi);
}

// Compute unit eigenvector for unreduced symmetric tridiagonal block (d[0..m-1], e[0..m-2])
// at eigenvalue lam, with MGS reorthogonalization against prev_vecs (each length m).
static std::vector<double> inverse_iteration_block(
    const double* d,
    const double* e,
    size_t m,
    double lam,
    double block_norm,
    uint64_t seed,
    const std::vector<std::vector<double>>& cluster_vecs) {
    if (m == 1) return {1.0};

    // Factor (T - lam*I) with tridiagonal Gaussian elimination + partial pivoting (LAPACK dlagtf)
    std::vector<double> u0(m);
    std::vector<double> u1(m, 0.0);
    std::vector<double> u2(m, 0.0);
    std::vector<double> mul(m - 1, 0.0);
    std::vector<uint8_t> swapped(m - 1, 0);

    for (size_t i = 0; i < m; ++i) {
        u0[i] = d[i] - lam;
        if (i + 1 < m) u1[i] = e[i];
    }

    const double piv_eps = std::max(1e-30, 1e-14 * block_norm);
    for (size_t i = 0; i + 1 < m; ++i) {
        double sub = e[i];
        if (std::abs(u0[i]) >= std::abs(sub)) {
            swapped[i] = 0;
            double piv = u0[i];
            if (std::abs(piv) < piv_eps) {
                piv = std::copysign(piv_eps, piv == 0.0 ? 1.0 : piv);
                u0[i] = piv;
            }
            double l = sub / piv;
            mul[i] = l;
            u0[i + 1] -= l * u1[i];
            u1[i + 1] -= l * u2[i];
        } else {
            swapped[i] = 1;
            double l = u0[i] / sub;
            mul[i] = l;
            double old_u0_next = u0[i + 1];
            double old_u1_next = (i + 2 < m) ? e[i + 1] : 0.0;
            double old_u1_curr = u1[i];
            u0[i] = sub;
            u1[i] = old_u0_next;
            u2[i] = old_u1_next;
            u0[i + 1] = old_u1_curr - l * old_u0_next;
            u1[i + 1] = -l * old_u1_next;
        }
    }
    if (std::abs(u0[m - 1]) < piv_eps) {
        u0[m - 1] = std::copysign(piv_eps, u0[m - 1] == 0.0 ? 1.0 : u0[m - 1]);
    }

    std::vector<double> x(m);
    std::mt19937_64 rng(seed);
    std::uniform_real_distribution<double> dist(-1.0, 1.0);
    for (size_t i = 0; i < m; ++i) x[i] = dist(rng);

    auto orthogonalize_and_norm = [&](std::vector<double>& v) {
        for (const auto& prev : cluster_vecs) {
            double dot = 0.0;
            for (size_t i = 0; i < m; ++i) dot += v[i] * prev[i];
            for (size_t i = 0; i < m; ++i) v[i] -= dot * prev[i];
        }
        double norm2 = 0.0;
        for (size_t i = 0; i < m; ++i) norm2 += v[i] * v[i];
        if (norm2 <= 1e-300) {
            for (size_t i = 0; i < m; ++i) v[i] = dist(rng);
            for (const auto& prev : cluster_vecs) {
                double dot = 0.0;
                for (size_t i = 0; i < m; ++i) dot += v[i] * prev[i];
                for (size_t i = 0; i < m; ++i) v[i] -= dot * prev[i];
            }
            norm2 = 0.0;
            for (size_t i = 0; i < m; ++i) norm2 += v[i] * v[i];
        }
        double inv = 1.0 / std::sqrt(std::max(norm2, 1e-300));
        for (size_t i = 0; i < m; ++i) v[i] *= inv;
    };

    orthogonalize_and_norm(x);
    for (int iter = 0; iter < 5; ++iter) {
        // Forward substitution with L and pivots
        for (size_t i = 0; i + 1 < m; ++i) {
            if (swapped[i]) {
                std::swap(x[i], x[i + 1]);
            }
            x[i + 1] -= mul[i] * x[i];
        }
        // Back substitution with U (band width u0, u1, u2)
        for (size_t idx = m; idx-- > 0;) {
            double rhs = x[idx];
            if (idx + 1 < m) rhs -= u1[idx] * x[idx + 1];
            if (idx + 2 < m) rhs -= u2[idx] * x[idx + 2];
            x[idx] = rhs / u0[idx];
        }
        orthogonalize_and_norm(x);
    }

    return x;
}

// Extract smallest `num_eigs` eigenpairs from pre-tridiagonalized (d, e, taus) and reflector
// matrix `A_ref` (lower triangle column j below subdiagonal j+1 stores reflector u_j[1:]).
template <typename MatrixScalar>
static void extract_tridiag_eigenpairs(const std::vector<MatrixScalar>& A_ref,
                                       size_t n,
                                       const std::vector<double>& d,
                                       const std::vector<double>& e,
                                       const std::vector<double>& taus,
                                       size_t num_eigs,
                                       std::vector<double>& out_vals,
                                       std::vector<double>& out_vecs_row_major) {
    // Split tridiagonal (d, e) into unreduced blocks
    struct TriBlock {
        size_t start = 0;
        size_t len = 0;
        double lo = 0.0;
        double hi = 0.0;
        double norm = 0.0;
        double pivmin = 1e-30;
        std::vector<double> e_sq;
    };

    double global_scale = 0.0;
    for (size_t i = 0; i < n; ++i) global_scale = std::max(global_scale, std::abs(d[i]));
    for (size_t i = 0; i + 1 < n; ++i) global_scale = std::max(global_scale, std::abs(e[i]));
    const double eps_mach = std::numeric_limits<double>::epsilon();
    const double split_tol = eps_mach * std::max(1.0, global_scale);

    std::vector<TriBlock> blocks;
    size_t b_start = 0;
    for (size_t i = 0; i < n; ++i) {
        bool end_here = (i + 1 == n) || (std::abs(e[i]) <= split_tol * (std::abs(d[i]) + std::abs(d[i + 1]) + 1.0));
        if (end_here) {
            TriBlock blk;
            blk.start = b_start;
            blk.len = i + 1 - b_start;
            blk.e_sq.resize(blk.len > 1 ? blk.len - 1 : 0);
            double lo = std::numeric_limits<double>::infinity();
            double hi = -std::numeric_limits<double>::infinity();
            double bnorm = 0.0;
            for (size_t j = 0; j < blk.len; ++j) {
                double dj = d[b_start + j];
                double rad = 0.0;
                if (j > 0) {
                    double eprev = e[b_start + j - 1];
                    blk.e_sq[j - 1] = eprev * eprev;
                    rad += std::abs(eprev);
                    bnorm = std::max(bnorm, std::abs(eprev));
                }
                if (j + 1 < blk.len) {
                    rad += std::abs(e[b_start + j]);
                }
                lo = std::min(lo, dj - rad);
                hi = std::max(hi, dj + rad);
                bnorm = std::max(bnorm, std::abs(dj) + rad);
            }
            double pad = std::max(1e-12, 16.0 * eps_mach * std::max(1.0, bnorm));
            blk.lo = lo - pad;
            blk.hi = hi + pad;
            blk.norm = std::max(1.0, bnorm);
            blk.pivmin = std::max(1e-300, 1e-40 * blk.norm * blk.norm);
            blocks.push_back(std::move(blk));
            b_start = i + 1;
        }
    }

    double g_lo = std::numeric_limits<double>::infinity();
    double g_hi = -std::numeric_limits<double>::infinity();
    for (const auto& blk : blocks) {
        g_lo = std::min(g_lo, blk.lo);
        g_hi = std::max(g_hi, blk.hi);
    }

    auto global_sturm_count = [&](double x) {
        size_t total = 0;
        for (const auto& blk : blocks) {
            if (x < blk.lo) continue;
            if (x >= blk.hi) {
                total += blk.len;
                continue;
            }
            total += sturm_count_block(&d[blk.start], blk.e_sq.data(), blk.len, x, blk.pivmin);
        }
        return total;
    };

    const double g_tol = 1e-12 * std::max(1.0, global_scale);
    double cut_lo = g_lo;
    double cut_hi = g_hi;
    for (int iter = 0; iter < 80; ++iter) {
        if (cut_hi - cut_lo <= g_tol + 2.0 * eps_mach * (std::abs(cut_lo) + std::abs(cut_hi))) break;
        double mid = 0.5 * (cut_lo + cut_hi);
        if (global_sturm_count(mid) < num_eigs) {
            cut_lo = mid;
        } else {
            cut_hi = mid;
        }
    }
    double lambda_cutoff = cut_hi + std::max(1e-9, 100.0 * eps_mach * std::max(1.0, global_scale));

    struct CandPair {
        double val = 0.0;
        size_t block_idx = 0;
        size_t local_idx = 0;
    };
    std::vector<CandPair> candidates;
    for (size_t bi = 0; bi < blocks.size(); ++bi) {
        const auto& blk = blocks[bi];
        if (blk.lo > lambda_cutoff) continue;
        size_t cnt = (blk.hi <= lambda_cutoff)
                         ? blk.len
                         : sturm_count_block(&d[blk.start], blk.e_sq.data(), blk.len,
                                             lambda_cutoff, blk.pivmin);
        size_t take = std::min(cnt, num_eigs);
        for (size_t li = 0; li < take; ++li) {
            double ev = (blk.len == 1)
                            ? d[blk.start]
                            : bisect_block_eig(&d[blk.start], blk.e_sq.data(), blk.len, li,
                                               blk.lo, std::min(blk.hi, lambda_cutoff),
                                               blk.pivmin, g_tol);
            candidates.push_back({ev, bi, li});
        }
    }

    if (candidates.size() < num_eigs) {
        candidates.clear();
        for (size_t bi = 0; bi < blocks.size(); ++bi) {
            const auto& blk = blocks[bi];
            size_t take = std::min(blk.len, num_eigs);
            for (size_t li = 0; li < take; ++li) {
                double ev = (blk.len == 1)
                                ? d[blk.start]
                                : bisect_block_eig(&d[blk.start], blk.e_sq.data(), blk.len, li,
                                                   blk.lo, blk.hi, blk.pivmin, g_tol);
                candidates.push_back({ev, bi, li});
            }
        }
    }

    std::stable_sort(candidates.begin(), candidates.end(),
                     [](const auto& a, const auto& b) { return a.val < b.val; });
    if (candidates.size() > num_eigs) candidates.resize(num_eigs);

    std::vector<std::vector<size_t>> block_cand_indices(blocks.size());
    for (size_t ci = 0; ci < candidates.size(); ++ci) {
        block_cand_indices[candidates[ci].block_idx].push_back(ci);
    }

    out_vals.resize(candidates.size());
    for (size_t ci = 0; ci < candidates.size(); ++ci) {
        out_vals[ci] = candidates[ci].val;
    }

    out_vecs_row_major.assign(n * candidates.size(), 0.0);
    for (size_t bi = 0; bi < blocks.size(); ++bi) {
        const auto& c_list = block_cand_indices[bi];
        if (c_list.empty()) continue;
        const auto& blk = blocks[bi];
        double cluster_tol = 1e-3 * blk.norm;
        std::vector<std::vector<double>> cluster_vecs;
        double last_lam = -std::numeric_limits<double>::infinity();

        for (size_t k_idx = 0; k_idx < c_list.size(); ++k_idx) {
            size_t ci = c_list[k_idx];
            double lam = candidates[ci].val;
            if (lam - last_lam > cluster_tol) {
                cluster_vecs.clear();
            }
            uint64_t seed = 0x9e3779b97f4a7c15ULL ^ (ci * 0xbf58476d1ce4e5b9ULL);
            auto vec = inverse_iteration_block(&d[blk.start], &e[blk.start], blk.len, lam,
                                               blk.norm, seed, cluster_vecs);
            for (size_t j = 0; j < blk.len; ++j) {
                out_vecs_row_major[(blk.start + j) * candidates.size() + ci] = vec[j];
            }
            cluster_vecs.push_back(std::move(vec));
            last_lam = lam;
        }
    }

    // Back-transform Z = H_0 * H_1 * ... * H_{n-3} * Z
    const size_t k_cols = candidates.size();
    std::vector<double> dots(k_cols);
    for (size_t j = (n >= 3 ? n - 2 : 0); j-- > 0;) {
        double tau = taus[j];
        if (tau == 0.0) continue;
        size_t len = n - j - 1;
        std::fill_n(dots.data(), k_cols, 0.0);

        const double* z0 = out_vecs_row_major.data() + (j + 1) * k_cols;
        for (size_t c = 0; c < k_cols; ++c) dots[c] = z0[c];
        for (size_t r = 1; r < len; ++r) {
            double ur = static_cast<double>(A_ref[(j + 1 + r) * n + j]);
            const double* zr = out_vecs_row_major.data() + (j + 1 + r) * k_cols;
            for (size_t c = 0; c < k_cols; ++c) dots[c] += ur * zr[c];
        }

        double* z0_mut = out_vecs_row_major.data() + (j + 1) * k_cols;
        for (size_t c = 0; c < k_cols; ++c) z0_mut[c] -= tau * dots[c];
        for (size_t r = 1; r < len; ++r) {
            double scale_ur = tau * static_cast<double>(A_ref[(j + 1 + r) * n + j]);
            double* zr = out_vecs_row_major.data() + (j + 1 + r) * k_cols;
            for (size_t c = 0; c < k_cols; ++c) zr[c] -= scale_ur * dots[c];
        }
    }
}

// Compute smallest `num_eigs` eigenvalues and eigenvectors of symmetric row-major float32 A (n x n).
// Destroys A in place!
static void smallest_sym_eigenpairs(std::vector<float>& A,
                                    size_t n,
                                    size_t num_eigs,
                                    int num_threads,
                                    std::vector<double>& out_vals,
                                    std::vector<double>& out_vecs_row_major) {
    out_vals.clear();
    out_vecs_row_major.clear();
    if (n == 0 || num_eigs == 0) return;
    num_eigs = std::min(num_eigs, n);

    std::vector<double> d, e, taus;
    symmetric_tridiagonalize(A, n, d, e, taus, num_threads);
    extract_tridiag_eigenpairs(A, n, d, e, taus, num_eigs, out_vals, out_vecs_row_major);
}

// Unblocked double-precision symmetric tridiagonal eigensolver for small Rayleigh-Ritz matrices (m <= 256).
static void smallest_sym_eigenpairs_small_f64(std::vector<double>& H,
                                              size_t m,
                                              size_t num_eigs,
                                              std::vector<double>& out_vals,
                                              std::vector<double>& out_vecs_row_major) {
    out_vals.clear();
    out_vecs_row_major.clear();
    if (m == 0 || num_eigs == 0) return;
    num_eigs = std::min(num_eigs, m);

    std::vector<double> d(m, 0.0);
    std::vector<double> e(m > 1 ? m - 1 : 0, 0.0);
    std::vector<double> taus(m > 2 ? m - 2 : 0, 0.0);
    std::vector<double> v(m, 0.0);
    std::vector<double> w(m, 0.0);

    for (size_t j = 0; j + 2 < m; ++j) {
        d[j] = H[j * m + j];
        size_t len = m - j - 1;
        double alpha = H[(j + 1) * m + j];
        double xnorm_sq = 0.0;
        for (size_t r = 1; r < len; ++r) {
            double val = H[(j + 1 + r) * m + j];
            xnorm_sq += val * val;
        }
        if (xnorm_sq == 0.0) {
            e[j] = alpha;
            taus[j] = 0.0;
            for (size_t r = 1; r < len; ++r) H[(j + 1 + r) * m + j] = 0.0;
            continue;
        }
        double beta = -std::copysign(std::hypot(alpha, std::sqrt(xnorm_sq)), alpha);
        double inv_denom = 1.0 / (alpha - beta);
        double tau = (beta - alpha) / beta;
        e[j] = beta;
        taus[j] = tau;

        v[0] = 1.0;
        for (size_t r = 1; r < len; ++r) {
            double vr = H[(j + 1 + r) * m + j] * inv_denom;
            v[r] = vr;
            H[(j + 1 + r) * m + j] = vr;
        }
        H[(j + 1) * m + j] = beta;

        for (size_t r = 0; r < len; ++r) {
            w[r] = tau * dot_f64(&H[(j + 1 + r) * m + (j + 1)], v.data(), len);
        }
        double alpha_dot = 0.5 * tau * dot_f64(w.data(), v.data(), len);
        for (size_t r = 0; r < len; ++r) w[r] -= alpha_dot * v[r];

        for (size_t r = 0; r < len; ++r) {
            double vr = v[r];
            double wr = w[r];
            double* row_ptr = &H[(j + 1 + r) * m + (j + 1)];
            for (size_t c = 0; c <= r; ++c) {
                row_ptr[c] -= vr * w[c] + wr * v[c];
            }
        }
        for (size_t r = 0; r < len; ++r) {
            for (size_t c = 0; c < r; ++c) {
                H[(j + 1 + c) * m + (j + 1 + r)] = H[(j + 1 + r) * m + (j + 1 + c)];
            }
        }
    }
    if (m >= 2) {
        d[m - 2] = H[(m - 2) * m + (m - 2)];
        e[m - 2] = H[(m - 1) * m + (m - 2)];
        d[m - 1] = H[(m - 1) * m + (m - 1)];
    } else {
        d[0] = H[0];
    }

    extract_tridiag_eigenpairs(H, m, d, e, taus, num_eigs, out_vals, out_vecs_row_major);
}

// Sparse CSR Block Preconditioned Davidson eigensolver for pruned graph Laplacians (n > 512).
// Returns false if residual target is not reached so caller can fall back to dense tridiag.
static bool sparse_block_davidson(const std::vector<float>& laplacian,
                                  size_t n,
                                  size_t num_eigs,
                                  int num_threads,
                                  std::vector<double>& out_vals,
                                  std::vector<double>& out_vecs_row_major) {
    if (n == 0 || num_eigs == 0) return true;
    num_eigs = std::min(num_eigs, n);

    std::vector<size_t> row_ptr(n + 1, 0);
    std::vector<uint32_t> col_idx;
    std::vector<double> vals;
    std::vector<double> diag(n, 0.0);
    size_t est_nnz = std::max<size_t>(n, static_cast<size_t>(0.05 * static_cast<double>(n) * n));
    col_idx.reserve(est_nnz);
    vals.reserve(est_nnz);

    double scale = 1.0;
    for (size_t r = 0; r < n; ++r) {
        const float* row = laplacian.data() + r * n;
        diag[r] = static_cast<double>(row[r]);
        scale = std::max(scale, std::abs(diag[r]));
        for (size_t c = 0; c < n; ++c) {
            float v = row[c];
            if (v != 0.0f) {
                col_idx.push_back(static_cast<uint32_t>(c));
                vals.push_back(static_cast<double>(v));
            }
        }
        row_ptr[r + 1] = col_idx.size();
    }

    const size_t p = std::min(n, std::max<size_t>(num_eigs + 24, 56));
    const size_t b = 16;
    const size_t max_sub = std::min(n, size_t{160});
    const double tol = 1e-4;
    const double fallback_tol = 1e-3;
    const int max_steps = 80;

    LinearAlgebraPool pool(num_threads);

    auto csr_spmm_cols = [&](const std::vector<double>& X_cols, size_t col_start, size_t k_cols,
                             std::vector<double>& Y_cols, size_t y_col_start) {
        auto run_rows = [&](size_t r0, size_t r1) {
            // Stack buffer avoids heap alloc inside row loop for k_cols <= max_sub.
            std::vector<double> acc(k_cols);
            for (size_t r = r0; r < r1; ++r) {
                std::fill_n(acc.data(), k_cols, 0.0);
                size_t nz0 = row_ptr[r];
                size_t nz1 = row_ptr[r + 1];
                for (size_t nz = nz0; nz < nz1; ++nz) {
                    uint32_t col = col_idx[nz];
                    double a_val = vals[nz];
                    for (size_t k = 0; k < k_cols; ++k) {
                        acc[k] += a_val * X_cols[(col_start + k) * n + col];
                    }
                }
                for (size_t k = 0; k < k_cols; ++k) {
                    Y_cols[(y_col_start + k) * n + r] = acc[k];
                }
            }
        };
        if (pool.thread_count() > 1 && n >= 256) {
            pool.parallel_for_threads(pool.thread_count(), [&](int tid, int nt) {
                size_t r0 = (n * static_cast<size_t>(tid)) / static_cast<size_t>(nt);
                size_t r1 = (n * static_cast<size_t>(tid + 1)) / static_cast<size_t>(nt);
                run_rows(r0, r1);
            });
        } else {
            run_rows(0, n);
        }
    };

    // Column-major subspace bases Q, LQ: capacity max_sub * n
    std::vector<double> Q(max_sub * n, 0.0);
    std::vector<double> LQ(max_sub * n, 0.0);
    std::vector<double> U(p * n, 0.0);
    std::vector<double> LU(p * n, 0.0);
    std::vector<double> H_full(max_sub * max_sub, 0.0);
    std::vector<double> H_work;

    // Initialize orthonormal basis Q[:, 0..p-1] with deterministic RNG
    {
        std::mt19937_64 rng(42);
        std::normal_distribution<double> nd(0.0, 1.0);
        for (size_t j = 0; j < p; ++j) {
            double* qj = Q.data() + j * n;
            for (size_t r = 0; r < n; ++r) qj[r] = nd(rng);
            for (int pass = 0; pass < 2; ++pass) {
                for (size_t prev = 0; prev < j; ++prev) {
                    const double* qp = Q.data() + prev * n;
                    double dot = dot_f64(qp, qj, n);
                    for (size_t r = 0; r < n; ++r) qj[r] -= dot * qp[r];
                }
            }
            double nrm = std::sqrt(std::max(dot_f64(qj, qj, n), 1e-300));
            double inv = 1.0 / nrm;
            for (size_t r = 0; r < n; ++r) qj[r] *= inv;
        }
    }

    size_t m = p;
    csr_spmm_cols(Q, 0, p, LQ, 0);

    auto fill_H_cols = [&](size_t col_from, size_t col_to) {
        for (size_t c = col_from; c < col_to; ++c) {
            const double* lqc = LQ.data() + c * n;
            for (size_t r = 0; r <= c; ++r) {
                const double* qr = Q.data() + r * n;
                const double* lqr = LQ.data() + r * n;
                const double* qc = Q.data() + c * n;
                double v = 0.5 * (dot_f64(qr, lqc, n) + dot_f64(qc, lqr, n));
                H_full[r * max_sub + c] = v;
                H_full[c * max_sub + r] = v;
            }
        }
    };
    fill_H_cols(0, m);

    std::vector<double> thetas(p, 0.0);
    std::vector<double> Y_vecs;
    std::vector<double> res_norms(p, 0.0);
    std::vector<double> R_buf(p * n, 0.0);
    std::vector<double> W_buf(b * n, 0.0);
    double max_res = std::numeric_limits<double>::infinity();

    for (int step = 0; step < max_steps; ++step) {
        H_work.resize(m * m);
        for (size_t r = 0; r < m; ++r) {
            std::memcpy(H_work.data() + r * m, H_full.data() + r * max_sub, m * sizeof(double));
        }
        std::vector<double> ritz_vals;
        smallest_sym_eigenpairs_small_f64(H_work, m, p, ritz_vals, Y_vecs);
        for (size_t j = 0; j < p; ++j) thetas[j] = ritz_vals[j];

        // Compute U = Q * Y[:, 0..p-1] and LU = LQ * Y[:, 0..p-1] in column-parallel fashion
        auto build_ritz_cols = [&](int tid, int nt) {
            size_t j0 = (p * static_cast<size_t>(tid)) / static_cast<size_t>(nt);
            size_t j1 = (p * static_cast<size_t>(tid + 1)) / static_cast<size_t>(nt);
            for (size_t j = j0; j < j1; ++j) {
                double* uj = U.data() + j * n;
                double* luj = LU.data() + j * n;
                std::fill_n(uj, n, 0.0);
                std::fill_n(luj, n, 0.0);
                for (size_t c = 0; c < m; ++c) {
                    double ycj = Y_vecs[c * p + j];
                    if (ycj == 0.0) continue;
                    const double* qc = Q.data() + c * n;
                    const double* lqc = LQ.data() + c * n;
                    for (size_t r = 0; r < n; ++r) {
                        uj[r] += ycj * qc[r];
                        luj[r] += ycj * lqc[r];
                    }
                }
            }
        };
        if (pool.thread_count() > 1) {
            pool.parallel_for_threads(pool.thread_count(), build_ritz_cols);
        } else {
            build_ritz_cols(0, 1);
        }

        // Compute residuals on target eigenpairs 0..num_eigs-1
        max_res = 0.0;
        std::vector<size_t> unconv;
        for (size_t j = 0; j < num_eigs; ++j) {
            const double* uj = U.data() + j * n;
            const double* luj = LU.data() + j * n;
            double* rj = R_buf.data() + j * n;
            double lam = thetas[j];
            double rn2 = 0.0;
            for (size_t r = 0; r < n; ++r) {
                double diff = luj[r] - lam * uj[r];
                rj[r] = diff;
                rn2 += diff * diff;
            }
            double rn = std::sqrt(rn2);
            res_norms[j] = rn;
            max_res = std::max(max_res, rn);
            if (rn > tol * scale) unconv.push_back(j);
        }

        if (unconv.empty() || max_res <= tol * scale) break;

        std::sort(unconv.begin(), unconv.end(),
                  [&](size_t a_idx, size_t b_idx) { return res_norms[a_idx] > res_norms[b_idx]; });
        size_t n_cand = std::min(b, unconv.size());

        // Diagonal Davidson preconditioner into W_buf
        for (size_t j = 0; j < n_cand; ++j) {
            size_t idx = unconv[j];
            double lam = thetas[idx];
            const double* rj = R_buf.data() + idx * n;
            double* wj = W_buf.data() + j * n;
            for (size_t r = 0; r < n; ++r) {
                double denom = diag[r] - lam;
                if (std::abs(denom) < 0.5) denom = (denom >= 0.0) ? 0.5 : -0.5;
                wj[r] = rj[r] / denom;
            }
        }

        // Thick restart when subspace would exceed max_sub
        if (m + n_cand > max_sub) {
            std::memcpy(Q.data(), U.data(), p * n * sizeof(double));
            std::memcpy(LQ.data(), LU.data(), p * n * sizeof(double));
            m = p;
            fill_H_cols(0, m);
        }

        // Orthonormalize candidates W against Q (2 passes) + previous surviving W columns
        size_t accepted = 0;
        for (size_t j = 0; j < n_cand; ++j) {
            double* wj = W_buf.data() + j * n;
            double init_nrm = std::sqrt(dot_f64(wj, wj, n));
            if (init_nrm <= 1e-12) continue;
            double inv_init = 1.0 / init_nrm;
            for (size_t r = 0; r < n; ++r) wj[r] *= inv_init;

            for (int pass = 0; pass < 2; ++pass) {
                for (size_t c = 0; c < m; ++c) {
                    const double* qc = Q.data() + c * n;
                    double dot = dot_f64(qc, wj, n);
                    for (size_t r = 0; r < n; ++r) wj[r] -= dot * qc[r];
                }
                for (size_t prev = 0; prev < accepted; ++prev) {
                    const double* q_acc = Q.data() + (m + prev) * n;
                    double dot = dot_f64(q_acc, wj, n);
                    for (size_t r = 0; r < n; ++r) wj[r] -= dot * q_acc[r];
                }
            }
            double nrm = std::sqrt(dot_f64(wj, wj, n));
            if (nrm > 1e-10) {
                double* dst = Q.data() + (m + accepted) * n;
                double inv = 1.0 / nrm;
                for (size_t r = 0; r < n; ++r) dst[r] = wj[r] * inv;
                ++accepted;
            }
        }

        if (accepted == 0) break;

        csr_spmm_cols(Q, m, accepted, LQ, m);
        fill_H_cols(m, m + accepted);
        m += accepted;
    }

    if (max_res > fallback_tol * scale) {
        return false;
    }

    out_vals.assign(thetas.begin(), thetas.begin() + static_cast<std::ptrdiff_t>(num_eigs));
    out_vecs_row_major.resize(n * num_eigs);
    for (size_t r = 0; r < n; ++r) {
        for (size_t c = 0; c < num_eigs; ++c) {
            out_vecs_row_major[r * num_eigs + c] = U[c * n + r];
        }
    }
    return true;
}

static std::vector<int> kmeans_plus_plus(const double* points,
                                         size_t n_samples,
                                         size_t n_dims,
                                         size_t k,
                                         int n_init = 10,
                                         int max_iter = 300,
                                         double tol = 1e-4,
                                         uint64_t seed = 0) {
    if (n_samples == 0) return {};
    if (k <= 1) return std::vector<int>(n_samples, 0);
    if (k >= n_samples) {
        std::vector<int> out(n_samples);
        std::iota(out.begin(), out.end(), 0);
        return out;
    }

    std::vector<double> x_norm_sq(n_samples, 0.0);
    double tol_scaled = tol;
    if (n_dims > 0) {
        std::vector<double> col_mean(n_dims, 0.0);
        for (size_t i = 0; i < n_samples; ++i) {
            const double* xi = points + i * n_dims;
            double n2 = 0.0;
            for (size_t d = 0; d < n_dims; ++d) {
                n2 += xi[d] * xi[d];
                col_mean[d] += xi[d];
            }
            x_norm_sq[i] = n2;
        }
        for (size_t d = 0; d < n_dims; ++d) col_mean[d] /= static_cast<double>(n_samples);
        double var_sum = 0.0;
        for (size_t i = 0; i < n_samples; ++i) {
            const double* xi = points + i * n_dims;
            for (size_t d = 0; d < n_dims; ++d) {
                double diff = xi[d] - col_mean[d];
                var_sum += diff * diff;
            }
        }
        tol_scaled = tol * (var_sum / static_cast<double>(n_samples * n_dims));
    }

    std::mt19937_64 rng(seed);
    std::uniform_real_distribution<double> u01(0.0, 1.0);
    double best_inertia = std::numeric_limits<double>::infinity();
    std::vector<int> best_labels(n_samples, 0);

    std::vector<double> centers(k * n_dims);
    std::vector<double> new_centers(k * n_dims);
    std::vector<double> closest_sq(n_samples);
    std::vector<double> c_norm_sq(k);
    std::vector<int> labels(n_samples);
    std::vector<double> min_dists(n_samples);
    std::vector<size_t> counts(k);
    std::vector<double> cdf(n_samples);

    for (int init_run = 0; init_run < std::max(1, n_init); ++init_run) {
        size_t first_idx = rng() % n_samples;
        std::memcpy(centers.data(), points + first_idx * n_dims, n_dims * sizeof(double));
        for (size_t i = 0; i < n_samples; ++i) {
            double ds = 0.0;
            const double* xi = points + i * n_dims;
            for (size_t d = 0; d < n_dims; ++d) {
                double diff = xi[d] - centers[d];
                ds += diff * diff;
            }
            closest_sq[i] = ds;
        }

        for (size_t c = 1; c < k; ++c) {
            double total = 0.0;
            for (size_t i = 0; i < n_samples; ++i) total += closest_sq[i];
            size_t chosen = 0;
            if (!std::isfinite(total) || total <= 0.0) {
                chosen = rng() % n_samples;
            } else {
                double inv = 1.0 / total;
                double acc = 0.0;
                for (size_t i = 0; i < n_samples; ++i) {
                    acc += closest_sq[i] * inv;
                    cdf[i] = acc;
                }
                cdf.back() = 1.0;
                double r = u01(rng);
                auto it = std::upper_bound(cdf.begin(), cdf.end(), r);
                chosen = std::min<size_t>(n_samples - 1,
                                          static_cast<size_t>(it - cdf.begin()));
            }
            std::memcpy(centers.data() + c * n_dims, points + chosen * n_dims,
                        n_dims * sizeof(double));
            for (size_t i = 0; i < n_samples; ++i) {
                double ds = 0.0;
                const double* xi = points + i * n_dims;
                const double* cc = centers.data() + c * n_dims;
                for (size_t d = 0; d < n_dims; ++d) {
                    double diff = xi[d] - cc[d];
                    ds += diff * diff;
                }
                closest_sq[i] = std::min(closest_sq[i], ds);
            }
        }

        std::fill(labels.begin(), labels.end(), 0);
        min_dists = closest_sq;
        for (int iter = 0; iter < max_iter; ++iter) {
            for (size_t j = 0; j < k; ++j) {
                double n2 = 0.0;
                const double* cj = centers.data() + j * n_dims;
                for (size_t d = 0; d < n_dims; ++d) n2 += cj[d] * cj[d];
                c_norm_sq[j] = n2;
            }

            for (size_t i = 0; i < n_samples; ++i) {
                const double* xi = points + i * n_dims;
                double best_d = std::numeric_limits<double>::infinity();
                int best_j = 0;
                for (size_t j = 0; j < k; ++j) {
                    const double* cj = centers.data() + j * n_dims;
                    double dot = 0.0;
                    for (size_t d = 0; d < n_dims; ++d) dot += xi[d] * cj[d];
                    double dist2 = std::max(0.0, x_norm_sq[i] + c_norm_sq[j] - 2.0 * dot);
                    if (dist2 < best_d) {
                        best_d = dist2;
                        best_j = static_cast<int>(j);
                    }
                }
                labels[i] = best_j;
                min_dists[i] = best_d;
            }

            std::fill(new_centers.begin(), new_centers.end(), 0.0);
            std::fill(counts.begin(), counts.end(), 0);
            for (size_t i = 0; i < n_samples; ++i) {
                size_t j = static_cast<size_t>(labels[i]);
                ++counts[j];
                double* nc = new_centers.data() + j * n_dims;
                const double* xi = points + i * n_dims;
                for (size_t d = 0; d < n_dims; ++d) nc[d] += xi[d];
            }
            for (size_t j = 0; j < k; ++j) {
                if (counts[j] > 0) {
                    double inv = 1.0 / static_cast<double>(counts[j]);
                    double* nc = new_centers.data() + j * n_dims;
                    for (size_t d = 0; d < n_dims; ++d) nc[d] *= inv;
                } else {
                    size_t farthest = 0;
                    for (size_t i = 1; i < n_samples; ++i) {
                        if (min_dists[i] > min_dists[farthest]) farthest = i;
                    }
                    std::memcpy(new_centers.data() + j * n_dims,
                                points + farthest * n_dims,
                                n_dims * sizeof(double));
                    min_dists[farthest] = -1.0;
                }
            }

            double shift = 0.0;
            for (size_t idx = 0; idx < centers.size(); ++idx) {
                double diff = new_centers[idx] - centers[idx];
                shift += diff * diff;
            }
            centers.swap(new_centers);
            if (shift <= tol_scaled) break;
        }

        double inertia = 0.0;
        for (size_t i = 0; i < n_samples; ++i) inertia += std::max(0.0, min_dists[i]);
        if (inertia < best_inertia) {
            best_inertia = inertia;
            best_labels = labels;
        }
    }

    return best_labels;
}

static std::vector<int> unique_sorted_ints(const std::vector<int>& v) {
    std::vector<int> u = v;
    std::sort(u.begin(), u.end());
    u.erase(std::unique(u.begin(), u.end()), u.end());
    return u;
}

static std::vector<int> filter_minor_clusters(const std::vector<int>& labels,
                                              const float* embeddings,
                                              size_t n_samples,
                                              size_t dim,
                                              int min_cluster_size) {
    auto cset = unique_sorted_ints(labels);
    std::vector<int> csize(cset.size(), 0);
    for (int l : labels) {
        size_t pos = static_cast<size_t>(std::lower_bound(cset.begin(), cset.end(), l) - cset.begin());
        ++csize[pos];
    }

    std::vector<int> minor_set;
    std::vector<int> major_cset;
    for (size_t idx = 0; idx < cset.size(); ++idx) {
        if (csize[idx] < min_cluster_size) minor_set.push_back(cset[idx]);
        else major_cset.push_back(cset[idx]);
    }
    if (minor_set.empty()) return labels;
    if (major_cset.empty()) return std::vector<int>(n_samples, 0);

    std::vector<double> major_centers(major_cset.size() * dim, 0.0);
    std::vector<size_t> major_counts(major_cset.size(), 0);
    for (size_t i = 0; i < n_samples; ++i) {
        auto it = std::lower_bound(major_cset.begin(), major_cset.end(), labels[i]);
        if (it != major_cset.end() && *it == labels[i]) {
            size_t mi = static_cast<size_t>(it - major_cset.begin());
            ++major_counts[mi];
            double* mc = major_centers.data() + mi * dim;
            const float* emb = embeddings + i * dim;
            for (size_t d = 0; d < dim; ++d) mc[d] += static_cast<double>(emb[d]);
        }
    }
    for (size_t mi = 0; mi < major_cset.size(); ++mi) {
        double inv_cnt = 1.0 / static_cast<double>(major_counts[mi]);
        double* mc = major_centers.data() + mi * dim;
        double n2 = 0.0;
        for (size_t d = 0; d < dim; ++d) {
            mc[d] *= inv_cnt;
            n2 += mc[d] * mc[d];
        }
        double inv_norm = 1.0 / std::max(std::sqrt(n2), 1e-12);
        for (size_t d = 0; d < dim; ++d) mc[d] *= inv_norm;
    }

    std::vector<int> updated = labels;
    for (size_t i = 0; i < n_samples; ++i) {
        if (std::binary_search(minor_set.begin(), minor_set.end(), labels[i])) {
            const float* vec = embeddings + i * dim;
            double vnorm2 = 0.0;
            for (size_t d = 0; d < dim; ++d) vnorm2 += static_cast<double>(vec[d]) * vec[d];
            double inv_v = 1.0 / std::max(std::sqrt(vnorm2), 1e-12);

            double best_sim = -std::numeric_limits<double>::infinity();
            size_t best_mi = 0;
            for (size_t mi = 0; mi < major_cset.size(); ++mi) {
                const double* mc = major_centers.data() + mi * dim;
                double dot = 0.0;
                for (size_t d = 0; d < dim; ++d) dot += static_cast<double>(vec[d]) * inv_v * mc[d];
                if (dot > best_sim) {
                    best_sim = dot;
                    best_mi = mi;
                }
            }
            updated[i] = major_cset[best_mi];
        }
    }
    return updated;
}

static std::vector<int> merge_by_cosine(const std::vector<int>& labels,
                                        const float* embeddings,
                                        size_t n_samples,
                                        size_t dim,
                                        double threshold) {
    std::vector<int> updated = labels;
    while (true) {
        auto cset = unique_sorted_ints(updated);
        if (cset.size() <= 1) return updated;

        std::vector<double> centers(cset.size() * dim, 0.0);
        std::vector<size_t> counts(cset.size(), 0);
        for (size_t i = 0; i < n_samples; ++i) {
            size_t ci = static_cast<size_t>(
                std::lower_bound(cset.begin(), cset.end(), updated[i]) - cset.begin());
            ++counts[ci];
            double* dst = centers.data() + ci * dim;
            const float* emb = embeddings + i * dim;
            for (size_t d = 0; d < dim; ++d) dst[d] += static_cast<double>(emb[d]);
        }
        for (size_t ci = 0; ci < cset.size(); ++ci) {
            double inv_cnt = 1.0 / static_cast<double>(counts[ci]);
            double* dst = centers.data() + ci * dim;
            double n2 = 0.0;
            for (size_t d = 0; d < dim; ++d) {
                dst[d] *= inv_cnt;
                n2 += dst[d] * dst[d];
            }
            double inv_norm = 1.0 / std::max(std::sqrt(n2), 1e-12);
            for (size_t d = 0; d < dim; ++d) dst[d] *= inv_norm;
        }

        double best_sim = -std::numeric_limits<double>::infinity();
        size_t best_i = 0;
        size_t best_j = 1;
        for (size_t i = 0; i < cset.size(); ++i) {
            for (size_t j = 0; j < cset.size(); ++j) {
                if (i == j) continue;
                double sim = dot_f64(centers.data() + i * dim, centers.data() + j * dim, dim);
                if (sim > best_sim) {
                    best_sim = sim;
                    best_i = i;
                    best_j = j;
                }
            }
        }
        if (best_sim < threshold) return updated;
        int keep = cset[best_i];
        int drop = cset[best_j];
        for (int& l : updated) {
            if (l == drop) l = keep;
        }
    }
}

static void solve_laplacian_eigenpairs(std::vector<float>& laplacian,
                                       size_t n,
                                       size_t num_eigs,
                                       int num_threads,
                                       std::vector<double>& out_vals,
                                       std::vector<double>& out_vecs_row_major) {
    if (n > 512 &&
        sparse_block_davidson(laplacian, n, num_eigs, num_threads, out_vals, out_vecs_row_major)) {
        return;
    }
    smallest_sym_eigenpairs(laplacian, n, num_eigs, num_threads, out_vals, out_vecs_row_major);
}

static std::vector<int> run_spectral_clusterer(const float* embeddings,
                                               size_t n_samples,
                                               size_t dim,
                                               int num_threads) {
    if (n_samples == 0) return {};
    if (n_samples < static_cast<size_t>(kDefaultClusterLine)) {
        return std::vector<int>(n_samples, 0);
    }

    // L2 normalize embeddings
    std::vector<float> norm_embs(n_samples * dim);
    for (size_t i = 0; i < n_samples; ++i) {
        const float* src = embeddings + i * dim;
        float* dst = norm_embs.data() + i * dim;
        double n2 = 0.0;
        for (size_t d = 0; d < dim; ++d) n2 += static_cast<double>(src[d]) * src[d];
        float inv = static_cast<float>(1.0 / std::max(std::sqrt(n2), 1e-12));
        for (size_t d = 0; d < dim; ++d) dst[d] = src[d] * inv;
    }

    // Cosine similarity matrix (row-major float32 matching spectral.py Laplacian & eigensolver)
    std::vector<float> laplacian(n_samples * n_samples, 0.0f);
    auto compute_sim_rows = [&](size_t r0, size_t r1) {
        for (size_t i = r0; i < r1; ++i) {
            const float* ei = norm_embs.data() + i * dim;
            float* row = laplacian.data() + i * n_samples;
            for (size_t j = 0; j < n_samples; ++j) {
                row[j] = dot_f32(ei, norm_embs.data() + j * dim, dim);
            }
        }
    };
    if (num_threads > 1 && n_samples >= 128) {
        std::vector<std::thread> ts;
        for (int tid = 0; tid < num_threads; ++tid) {
            size_t r0 = (n_samples * static_cast<size_t>(tid)) / static_cast<size_t>(num_threads);
            size_t r1 = (n_samples * static_cast<size_t>(tid + 1)) / static_cast<size_t>(num_threads);
            ts.emplace_back([&, r0, r1]() { compute_sim_rows(r0, r1); });
        }
        for (auto& t : ts) t.join();
    } else {
        compute_sim_rows(0, n_samples);
    }

    // p_pruning per row
    int n_elems = std::min(static_cast<int>((1.0 - kDefaultPval) * static_cast<double>(n_samples)),
                           static_cast<int>(n_samples) - kDefaultMinPnum);
    if (n_elems > 0) {
        std::vector<float> row_copy(n_samples);
        for (size_t i = 0; i < n_samples; ++i) {
            float* row = laplacian.data() + i * n_samples;
            std::memcpy(row_copy.data(), row, n_samples * sizeof(float));
            std::nth_element(row_copy.begin(), row_copy.begin() + (n_elems - 1), row_copy.end());
            float cutoff_val = row_copy[static_cast<size_t>(n_elems - 1)];
            int zeroed = 0;
            for (size_t j = 0; j < n_samples; ++j) {
                if (row[j] < cutoff_val) {
                    row[j] = 0.0f;
                    ++zeroed;
                }
            }
            for (size_t j = 0; j < n_samples && zeroed < n_elems; ++j) {
                if (row[j] == cutoff_val) {
                    row[j] = 0.0f;
                    ++zeroed;
                }
            }
        }
    }

    // Exact match to spectral.py: sym = 0.5*(P + P^T); diag(sym)=0; degree = sum(|sym|); L = diag(degree) - sym
    for (size_t i = 0; i < n_samples; ++i) {
        laplacian[i * n_samples + i] = 0.0f;
        for (size_t j = i + 1; j < n_samples; ++j) {
            float sym = 0.5f * (laplacian[i * n_samples + j] + laplacian[j * n_samples + i]);
            laplacian[i * n_samples + j] = -sym;
            laplacian[j * n_samples + i] = -sym;
        }
    }
    for (size_t i = 0; i < n_samples; ++i) {
        double deg = 0.0;
        float* row = laplacian.data() + i * n_samples;
        for (size_t j = 0; j < n_samples; ++j) {
            if (j != i) deg += std::abs(static_cast<double>(row[j]));
        }
        row[i] = static_cast<float>(deg);
    }

    size_t num_eigs = std::min<size_t>(kMaxSpeakers + 1, n_samples);
    std::vector<double> eig_vals;
    std::vector<double> eig_vecs;
    solve_laplacian_eigenpairs(laplacian, n_samples, num_eigs, num_threads, eig_vals, eig_vecs);

    int num_of_spk = kMinSpeakers;
    size_t gap_end = std::min<size_t>(kMaxSpeakers + 1, eig_vals.size());
    size_t gap_start = static_cast<size_t>(kMinSpeakers - 1);
    if (gap_end > gap_start + 1) {
        double max_gap = -std::numeric_limits<double>::infinity();
        size_t best_gap_idx = 0;
        for (size_t idx = 0; gap_start + idx + 1 < gap_end; ++idx) {
            double g = eig_vals[gap_start + idx + 1] - eig_vals[gap_start + idx];
            if (g > max_gap) {
                max_gap = g;
                best_gap_idx = idx;
            }
        }
        num_of_spk = static_cast<int>(best_gap_idx) + kMinSpeakers;
    }

    // Extract first num_of_spk columns into spec_embs (n_samples x num_of_spk)
    size_t k_spk = static_cast<size_t>(num_of_spk);
    std::vector<double> spec_embs(n_samples * k_spk);
    size_t k_cols = eig_vals.size();
    for (size_t i = 0; i < n_samples; ++i) {
        for (size_t c = 0; c < k_spk; ++c) {
            spec_embs[i * k_spk + c] = eig_vecs[i * k_cols + c];
        }
    }

    auto labels = kmeans_plus_plus(spec_embs.data(), n_samples, k_spk, k_spk);
    labels = filter_minor_clusters(labels, embeddings, n_samples, dim, kDefaultMinClusterSize);
    labels = merge_by_cosine(labels, embeddings, n_samples, dim, kDefaultMerCos);
    return labels;
}

static std::vector<int> merge_chunk_sums(const std::vector<double>& sums,
                                         size_t n_groups,
                                         size_t dim,
                                         double threshold) {
    std::vector<int> group(n_groups);
    std::iota(group.begin(), group.end(), 0);
    while (true) {
        auto ids = unique_sorted_ints(group);
        if (ids.size() <= 1) return group;

        std::vector<double> centroids(ids.size() * dim, 0.0);
        for (size_t i = 0; i < ids.size(); ++i) {
            double* dst = centroids.data() + i * dim;
            for (size_t g = 0; g < n_groups; ++g) {
                if (group[g] == ids[i]) {
                    const double* src = sums.data() + g * dim;
                    for (size_t d = 0; d < dim; ++d) dst[d] += src[d];
                }
            }
            double n2 = 0.0;
            for (size_t d = 0; d < dim; ++d) n2 += dst[d] * dst[d];
            double inv = 1.0 / std::max(std::sqrt(n2), 1e-12);
            for (size_t d = 0; d < dim; ++d) dst[d] *= inv;
        }

        double best_sim = -std::numeric_limits<double>::infinity();
        size_t best_l = 0;
        size_t best_r = 1;
        for (size_t l = 0; l < ids.size(); ++l) {
            for (size_t r = 0; r < ids.size(); ++r) {
                if (l == r) continue;
                double sim = dot_f64(centroids.data() + l * dim, centroids.data() + r * dim, dim);
                if (sim > best_sim) {
                    best_sim = sim;
                    best_l = l;
                    best_r = r;
                }
            }
        }
        if (best_sim < threshold) return group;
        int keep = ids[best_l];
        int drop = ids[best_r];
        for (int& g : group) {
            if (g == drop) g = keep;
        }
    }
}

static std::vector<int> chunked_spectral_clustering(const std::vector<float>& embeddings,
                                                    size_t n_samples,
                                                    double max_memory_mb,
                                                    int num_threads) {
    double budget = max_memory_mb * 1024.0 * 1024.0;
    size_t pairs = static_cast<size_t>(std::floor(budget / static_cast<double>(kSpectralBytesPerPair)));
    size_t root = static_cast<size_t>(std::floor(std::sqrt(static_cast<double>(pairs))));
    while ((root + 1) * (root + 1) <= pairs) ++root;
    while (root * root > pairs) --root;
    size_t max_points = std::max(kMinChunkEmbeddings, root);

    if (n_samples <= max_points) {
        return run_spectral_clusterer(embeddings.data(), n_samples, kEmbeddingDim, num_threads);
    }

    size_t num_chunks = (n_samples + max_points - 1) / max_points;
    size_t base_size = n_samples / num_chunks;
    size_t remainder = n_samples % num_chunks;

    std::vector<int> labels(n_samples);
    std::vector<double> sums;
    size_t offset = 0;
    for (size_t c = 0; c < num_chunks; ++c) {
        size_t chunk_len = base_size + (c < remainder ? 1 : 0);
        auto chunk_labels = run_spectral_clusterer(
            embeddings.data() + offset * kEmbeddingDim, chunk_len, kEmbeddingDim, num_threads);
        auto unique_lbl = unique_sorted_ints(chunk_labels);
        for (int lbl : unique_lbl) {
            size_t group_id = sums.size() / kEmbeddingDim;
            sums.resize(sums.size() + kEmbeddingDim, 0.0);
            double* sum_dst = sums.data() + group_id * kEmbeddingDim;
            for (size_t i = 0; i < chunk_len; ++i) {
                if (chunk_labels[i] == lbl) {
                    labels[offset + i] = static_cast<int>(group_id);
                    const float* emb = embeddings.data() + (offset + i) * kEmbeddingDim;
                    for (size_t d = 0; d < kEmbeddingDim; ++d) {
                        sum_dst[d] += static_cast<double>(emb[d]);
                    }
                }
            }
        }
        offset += chunk_len;
    }

    auto merged_groups = merge_chunk_sums(sums, sums.size() / kEmbeddingDim, kEmbeddingDim, kDefaultMerCos);
    for (int& l : labels) l = merged_groups[static_cast<size_t>(l)];
    return labels;
}

// ============================================================================
// Speaker Output Building & JSON Output
// ============================================================================

static std::string speaker_label(size_t one_based_idx) {
    char buf[32];
    std::snprintf(buf, sizeof(buf), "SPEAKER_%02zu", one_based_idx);
    return buf;
}

static std::vector<SpeakerSegment> merge_segments(const std::vector<SpeakerSegment>& segments) {
    std::vector<SpeakerSegment> merged;
    bool has_current = false;
    SpeakerSegment current;
    for (const auto& seg : segments) {
        if (!has_current) {
            current = seg;
            has_current = true;
        } else if (current.speaker == seg.speaker &&
                   seg.start - current.end <= kMergeMaxGapSeconds) {
            current.end = seg.end;
        } else {
            merged.push_back(current);
            current = seg;
        }
    }
    if (has_current) merged.push_back(current);

    size_t idx = 0;
    while (idx < merged.size()) {
        if (merged[idx].end - merged[idx].start <= kMinMergedSegmentSeconds) {
            if (idx > 0 && idx + 1 < merged.size() &&
                merged[idx - 1].speaker == merged[idx + 1].speaker) {
                merged[idx - 1].end = merged[idx + 1].end;
                merged.erase(merged.begin() + static_cast<std::ptrdiff_t>(idx + 1));
            }
            merged.erase(merged.begin() + static_cast<std::ptrdiff_t>(idx));
        } else {
            ++idx;
        }
    }
    return merged;
}

static void build_speaker_outputs(const std::vector<float>& embeddings,
                                  const std::vector<VadSegment>& subsegments,
                                  const std::vector<int>& labels,
                                  DiarizationPayload& payload) {
    auto unique_lbl = unique_sorted_ints(labels);
    std::vector<size_t> remapped(labels.size());
    for (size_t i = 0; i < labels.size(); ++i) {
        remapped[i] = static_cast<size_t>(
            std::lower_bound(unique_lbl.begin(), unique_lbl.end(), labels[i]) - unique_lbl.begin());
    }

    size_t n_speakers = unique_lbl.size();
    std::vector<std::vector<float>> raw_centroids(n_speakers, std::vector<float>(kEmbeddingDim, 0.0f));
    std::vector<size_t> counts(n_speakers, 0);
    for (size_t i = 0; i < labels.size(); ++i) {
        size_t s = remapped[i];
        ++counts[s];
        const float* emb = embeddings.data() + i * kEmbeddingDim;
        for (int d = 0; d < kEmbeddingDim; ++d) {
            raw_centroids[s][d] += emb[d];
        }
    }
    for (size_t s = 0; s < n_speakers; ++s) {
        if (counts[s] > 0) {
            float inv = 1.0f / static_cast<float>(counts[s]);
            for (int d = 0; d < kEmbeddingDim; ++d) raw_centroids[s][d] *= inv;
        }
    }

    std::vector<SpeakerSegment> raw_segments;
    raw_segments.reserve(subsegments.size());
    for (size_t idx = 0; idx < subsegments.size(); ++idx) {
        double seg_st = std::max(0.0, subsegments[idx].start);
        double seg_ed = std::max(0.0, subsegments[idx].end);
        std::string spk = speaker_label(remapped[idx] + 1);
        if (idx == 0) {
            raw_segments.push_back({spk, seg_st, seg_ed});
        } else if (spk == raw_segments.back().speaker) {
            if (seg_st > raw_segments.back().end) {
                raw_segments.push_back({spk, seg_st, seg_ed});
            } else {
                raw_segments.back().end = seg_ed;
            }
        } else {
            if (seg_st < raw_segments.back().end) {
                double midpoint = std::max(0.0, (raw_segments.back().end + seg_st) / 2.0);
                raw_segments.back().end = midpoint;
                seg_st = midpoint;
            }
            raw_segments.push_back({spk, seg_st, seg_ed});
        }
    }

    std::vector<SpeakerSegment> merged = merge_segments(raw_segments);

    std::vector<std::pair<std::string, double>> speaker_times;
    for (const auto& seg : raw_segments) {
        bool found = false;
        for (auto& kv : speaker_times) {
            if (kv.first == seg.speaker) {
                kv.second += (seg.end - seg.start);
                found = true;
                break;
            }
        }
        if (!found) {
            speaker_times.emplace_back(seg.speaker, seg.end - seg.start);
        }
    }
    std::stable_sort(speaker_times.begin(), speaker_times.end(),
                     [](const auto& a, const auto& b) { return a.second > b.second; });

    auto map_speaker = [&](const std::string& old_spk) -> std::string {
        for (size_t i = 0; i < speaker_times.size(); ++i) {
            if (speaker_times[i].first == old_spk) return speaker_label(i + 1);
        }
        return old_spk;
    };

    for (auto& seg : raw_segments) seg.speaker = map_speaker(seg.speaker);
    for (auto& seg : merged) seg.speaker = map_speaker(seg.speaker);

    payload.speaker_centroids.clear();
    for (size_t i = 0; i < speaker_times.size(); ++i) {
        const std::string& old_spk = speaker_times[i].first;
        // old_spk is SPEAKER_XX (1-based index into raw_centroids)
        size_t old_idx = static_cast<size_t>(std::strtoull(old_spk.c_str() + 8, nullptr, 10)) - 1;
        if (old_idx < raw_centroids.size()) {
            payload.speaker_centroids.emplace_back(speaker_label(i + 1), std::move(raw_centroids[old_idx]));
        }
    }
    payload.raw_segments = std::move(raw_segments);
    payload.merged_segments = std::move(merged);
}

static void append_json_double(std::string& out, double value, const char* fmt = "%.12g") {
    char buf[64];
    std::snprintf(buf, sizeof(buf), fmt, value);
    // Avoid "-0" and ensure JSON parses numeric floats distinctly when desired.
    if (std::strcmp(buf, "-0") == 0) {
        out += "0.0";
        return;
    }
    bool has_dot_or_exp = false;
    for (const char* p = buf; *p; ++p) {
        if (*p == '.' || *p == 'e' || *p == 'E') {
            has_dot_or_exp = true;
            break;
        }
    }
    out += buf;
    if (!has_dot_or_exp) out += ".0";
}

static std::string serialize_payload_json(const DiarizationPayload& p) {
    if (p.empty) return "{\"empty\":true}\n";

    std::string out;
    out.reserve(p.raw_segments.size() * 64 + p.speaker_centroids.size() * 3000);
    out += "{\"empty\":false,";
    out += "\"raw_speakers_detected\":";
    out += std::to_string(p.speaker_centroids.size());
    out += ",\"merged_speakers_detected\":";
    size_t merged_spk = 0;
    {
        std::vector<std::string> seen;
        for (const auto& s : p.merged_segments) {
            if (std::find(seen.begin(), seen.end(), s.speaker) == seen.end()) seen.push_back(s.speaker);
        }
        merged_spk = seen.size();
    }
    out += std::to_string(merged_spk);
    out += ',';

    auto write_segments = [&](const char* key, const std::vector<SpeakerSegment>& segs) {
        out += '"';
        out += key;
        out += "\":[";
        for (size_t i = 0; i < segs.size(); ++i) {
            if (i > 0) out += ',';
            out += "{\"speaker\":\"";
            out += segs[i].speaker;
            out += "\",\"start\":";
            append_json_double(out, segs[i].start);
            out += ",\"end\":";
            append_json_double(out, segs[i].end);
            out += '}';
        }
        out += "],";
    };

    write_segments("raw_segments", p.raw_segments);
    write_segments("merged_segments", p.merged_segments);

    out += "\"vad\":[";
    for (size_t i = 0; i < p.vad.size(); ++i) {
        if (i > 0) out += ',';
        out += '[';
        append_json_double(out, p.vad[i].start);
        out += ',';
        append_json_double(out, p.vad[i].end);
        out += ']';
    }
    out += "],";

    out += "\"speaker_centroids\":{";
    for (size_t i = 0; i < p.speaker_centroids.size(); ++i) {
        if (i > 0) out += ',';
        out += '"';
        out += p.speaker_centroids[i].first;
        out += "\":[";
        const auto& vec = p.speaker_centroids[i].second;
        for (size_t d = 0; d < vec.size(); ++d) {
            if (d > 0) out += ',';
            append_json_double(out, static_cast<double>(vec[d]), "%.9g");
        }
        out += ']';
    }
    out += "},";

    out += "\"timing_stats\":{\"vad_time\":";
    append_json_double(out, std::round(p.timing.vad_time * 100.0) / 100.0, "%.2f");
    out += ",\"fbank_time\":";
    append_json_double(out, std::round(p.timing.fbank_time * 100.0) / 100.0, "%.2f");
    out += ",\"embeddings_time\":";
    append_json_double(out, std::round(p.timing.embeddings_time * 100.0) / 100.0, "%.2f");
    out += ",\"clustering_time\":";
    append_json_double(out, std::round(p.timing.clustering_time * 100.0) / 100.0, "%.2f");
    out += ",\"total_time\":";
    append_json_double(out, std::round(p.timing.total_time * 100.0) / 100.0, "%.2f");
    out += "}}\n";
    return out;
}

static DiarizationPayload run_diarization(const CliOptions& opts) {
    validate_cpu_device(opts.device);
    OrtApiWrapper ort;

    using Clock = std::chrono::steady_clock;
    auto total_start = Clock::now();

    auto samples = load_wav_16k_mono(opts.wav_path);

    auto t0 = Clock::now();
    auto vad_segments = detect_vad(ort, opts.vad_model_path, samples, opts.vad_workers);
    double vad_time = std::chrono::duration<double>(Clock::now() - t0).count();
    if (vad_segments.empty()) {
        DiarizationPayload empty_payload;
        empty_payload.empty = true;
        return empty_payload;
    }

    t0 = Clock::now();
    std::vector<VadSegment> subsegments;
    std::vector<size_t> region_indices;
    generate_subsegments(vad_segments, subsegments, region_indices);
    FbankContext fbank_ctx;
    auto fbanks = extract_subsegment_fbanks(
        fbank_ctx, samples, vad_segments, subsegments, region_indices, opts.fbank_workers);
    double fbank_time = std::chrono::duration<double>(Clock::now() - t0).count();

    t0 = Clock::now();
    auto embeddings =
        extract_campplus_embeddings(ort, opts.campplus_model_path, fbanks, opts.cpu_threads);
    double embeddings_time = std::chrono::duration<double>(Clock::now() - t0).count();

    t0 = Clock::now();
    int cluster_threads = std::min(kMaxCpuIntraOpThreads, hardware_thread_count());
    auto labels = chunked_spectral_clustering(
        embeddings, subsegments.size(), opts.clustering_max_memory_mb, cluster_threads);

    DiarizationPayload payload;
    payload.empty = false;
    payload.vad = std::move(vad_segments);
    build_speaker_outputs(embeddings, subsegments, labels, payload);
    double clustering_time = std::chrono::duration<double>(Clock::now() - t0).count();

    double total_time = std::chrono::duration<double>(Clock::now() - total_start).count();
    payload.timing = {vad_time, fbank_time, embeddings_time, clustering_time, total_time};
    return payload;
}

static CliOptions parse_args(int argc, char** argv) {
    CliOptions opts;
    auto next_val = [&](int& i, const char* flag) -> std::string {
        if (i + 1 >= argc) throw std::runtime_error(std::string("Missing value for ") + flag);
        return argv[++i];
    };
    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--wav") {
            opts.wav_path = next_val(i, "--wav");
        } else if (arg == "--vad-model") {
            opts.vad_model_path = next_val(i, "--vad-model");
        } else if (arg == "--campplus-model") {
            opts.campplus_model_path = next_val(i, "--campplus-model");
        } else if (arg == "--device") {
            opts.device = next_val(i, "--device");
        } else if (arg == "--clustering-max-memory-mb") {
            opts.clustering_max_memory_mb = std::stod(next_val(i, "--clustering-max-memory-mb"));
            if (!std::isfinite(opts.clustering_max_memory_mb) ||
                opts.clustering_max_memory_mb <= 0.0) {
                throw std::runtime_error("--clustering-max-memory-mb must be positive");
            }
        } else if (arg == "--vad-workers") {
            opts.vad_workers = std::stoi(next_val(i, "--vad-workers"));
        } else if (arg == "--cpu-threads") {
            opts.cpu_threads = std::stoi(next_val(i, "--cpu-threads"));
        } else if (arg == "--fbank-workers") {
            opts.fbank_workers = std::stoi(next_val(i, "--fbank-workers"));
        } else {
            throw std::runtime_error("Unknown argument: " + arg);
        }
    }
    if (opts.wav_path.empty() || opts.vad_model_path.empty() || opts.campplus_model_path.empty()) {
        throw std::runtime_error(
            "Required arguments: --wav <path> --vad-model <path> --campplus-model <path>");
    }
    return opts;
}

}  // namespace

#ifndef STT_DIARIZE_NO_MAIN
int main(int argc, char** argv) {
    try {
        CliOptions opts = parse_args(argc, argv);
        DiarizationPayload payload = run_diarization(opts);
        std::string json = serialize_payload_json(payload);
        std::fwrite(json.data(), 1, json.size(), stdout);
        return 0;
    } catch (const AudioFormatError& err) {
        std::fprintf(stderr, "%s\n", err.what());
        return 2;
    } catch (const std::exception& err) {
        std::fprintf(stderr, "%s\n", err.what());
        return 1;
    }
}
#endif
