#include "telemetry_native.hpp"

#include <fstream>
#include <sstream>
#include <cmath>
#include <cstring>
#include <algorithm>
#include <limits>
#include <charconv>
#include <numbers>
#include <unordered_map>
#include <brotli/encode.h>
#include <brotli/decode.h>

namespace telemetry {

static inline std::string to_lower(std::string_view s) {
    std::string res;
    res.reserve(s.size());
    for (char c : s) {
        res.push_back(static_cast<char>(std::tolower(static_cast<unsigned char>(c))));
    }
    return res;
}

static inline std::string_view trim(std::string_view s) {
    while (!s.empty() && std::isspace(static_cast<unsigned char>(s.front()))) {
        s.remove_prefix(1);
    }
    while (!s.empty() && std::isspace(static_cast<unsigned char>(s.back()))) {
        s.remove_suffix(1);
    }
    return s;
}

// Validates GPS coordinates and filters points outside the track boundary.
// 'has_ref' indicates if track reference coordinates (ref_lat, ref_lon) are active.
// Note: 'ref' refers to track geographic reference coordinates (not a reference lap).
// If has_ref is false, spatial distance filtering is skipped and only basic sanity checks apply.
static inline bool is_coordinate_within_bounds(
    double lat, double lon, double ref_lat, double ref_lon, double max_dist_m, bool has_ref
) {
    if (std::isnan(lat) || std::isnan(lon) || (lat == 0.0 && lon == 0.0)) return false;
    if (lat < -90.0 || lat > 90.0 || lon < -180.0 || lon > 180.0) return false;
    if (!has_ref) return true;
    double dlat = (lat - ref_lat) * 111000.0;
    double dlon = (lon - ref_lon) * 111000.0 * std::cos(ref_lat * (std::numbers::pi / 180.0));
    return (dlat * dlat + dlon * dlon) <= (max_dist_m * max_dist_m);
}

std::string extract_driver_name(const std::string& csv_path) {
    std::ifstream file(csv_path, std::ios::binary);
    if (!file.is_open()) return "";

    std::string line;
    while (std::getline(file, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        std::string_view sv = trim(line);
        if (sv.empty()) break; // End of metadata header

        size_t comma = line.find(',');
        if (comma != std::string::npos) {
            std::string_view key = trim(std::string_view(line.data(), comma));
            std::string_view val = trim(std::string_view(line.data() + comma + 1, line.size() - comma - 1));
            if (key == "Driver name" || key == "Configuration") {
                return std::string(val);
            }
        }
    }
    return "";
}

std::vector<double> smooth_values(const std::vector<double>& values) {
    size_t n = values.size();
    std::vector<double> smoothed(n);
    for (size_t i = 0; i < n; ++i) {
        if (std::isnan(values[i])) {
            smoothed[i] = std::numeric_limits<double>::quiet_NaN();
            continue;
        }
        double sum = 0.0;
        int count = 0;
        for (int k = -2; k <= 2; ++k) {
            long idx = static_cast<long>(i) + k;
            if (idx >= 0 && idx < static_cast<long>(n)) {
                double v = values[idx];
                if (!std::isnan(v)) {
                    sum += v;
                    count++;
                }
            }
        }
        smoothed[i] = count > 0 ? (sum / count) : std::numeric_limits<double>::quiet_NaN();
    }
    return smoothed;
}

static std::string compress_brotli(const std::string& data) {
    size_t max_size = BrotliEncoderMaxCompressedSize(data.size());
    std::string out;
    out.resize(max_size);
    size_t encoded_size = max_size;
    BROTLI_BOOL res = BrotliEncoderCompress(
        4, // quality 4 for speed & compression
        BROTLI_DEFAULT_WINDOW,
        BROTLI_MODE_GENERIC,
        data.size(),
        reinterpret_cast<const uint8_t*>(data.data()),
        &encoded_size,
        reinterpret_cast<uint8_t*>(&out[0])
    );
    if (!res) {
        return "";
    }
    out.resize(encoded_size);
    return out;
}

static std::string decompress_brotli(const char* data, size_t size) {
    if (size == 0) return "";
    BrotliDecoderState* state = BrotliDecoderCreateInstance(nullptr, nullptr, nullptr);
    if (!state) return "";

    std::string out;
    out.reserve(size * 4 + 64);
    uint8_t chunk[65536];

    size_t available_in = size;
    const uint8_t* next_in = reinterpret_cast<const uint8_t*>(data);
    BrotliDecoderResult result = BROTLI_DECODER_RESULT_NEEDS_MORE_OUTPUT;

    while (result == BROTLI_DECODER_RESULT_NEEDS_MORE_OUTPUT) {
        size_t available_out = sizeof(chunk);
        uint8_t* next_out = chunk;
        result = BrotliDecoderDecompressStream(
            state, &available_in, &next_in, &available_out, &next_out, nullptr
        );
        size_t written = sizeof(chunk) - available_out;
        if (written > 0) {
            out.append(reinterpret_cast<const char*>(chunk), written);
        }
    }

    BrotliDecoderDestroyInstance(state);
    if (result != BROTLI_DECODER_RESULT_SUCCESS) {
        return "";
    }
    return out;
}

std::string encode_channel_blocks(
    const double* values,
    size_t n,
    double preferred_scale
) {
    if (n == 0) {
        return compress_brotli("");
    }

    double scale = preferred_scale;
    if (!(scale > 0.0) || std::isnan(scale) || std::isinf(scale)) {
        double min_v = std::numeric_limits<double>::infinity();
        double max_v = -std::numeric_limits<double>::infinity();
        bool any_finite = false;
        for (size_t i = 0; i < n; ++i) {
            double v = values[i];
            if (!std::isnan(v) && !std::isinf(v)) {
                if (v < min_v) min_v = v;
                if (v > max_v) max_v = v;
                any_finite = true;
            }
        }
        if (!any_finite || max_v == min_v) {
            scale = 1.0;
        } else {
            scale = (max_v - min_v) / 32760.0;
            if (!(scale > 0.0)) scale = 1.0;
        }
    }

    std::string raw;
    raw.reserve(20 + n * sizeof(int16_t));
    std::vector<int16_t> block_deltas;
    block_deltas.reserve(n);

    size_t idx = 0;
    while (idx < n) {
        block_deltas.clear();
        double block_offset = 0.0;
        int64_t last_valid_q = 0;
        bool has_seen_valid = false;

        while (idx < n && block_deltas.size() < 0xFFFFFFFFULL) {
            double v = values[idx];
            if (std::isnan(v) || std::isinf(v)) {
                block_deltas.push_back(-32768);
                ++idx;
            } else if (!has_seen_valid) {
                block_offset = v;
                last_valid_q = 0;
                has_seen_valid = true;
                block_deltas.push_back(0);
                ++idx;
            } else {
                double q_flt = std::round((v - block_offset) / scale);
                if (q_flt < -9.0e15 || q_flt > 9.0e15) {
                    // Exceeds safe integer range relative to block_offset: start a new block
                    break;
                }
                int64_t q_val = static_cast<int64_t>(q_flt);
                int64_t diff = q_val - last_valid_q;
                if (diff < -32767 || diff > 32767) {
                    // Step exceeds int16 delta range: close current block and start a new block at idx
                    break;
                }
                block_deltas.push_back(static_cast<int16_t>(diff));
                last_valid_q = q_val;
                ++idx;
            }
        }

        uint32_t count = static_cast<uint32_t>(block_deltas.size());
        size_t old_size = raw.size();
        raw.resize(old_size + 20 + static_cast<size_t>(count) * sizeof(int16_t));
        std::memcpy(&raw[old_size], &block_offset, sizeof(double));
        std::memcpy(&raw[old_size + 8], &scale, sizeof(double));
        std::memcpy(&raw[old_size + 16], &count, sizeof(uint32_t));
        if (count > 0) {
            std::memcpy(
                &raw[old_size + 20],
                block_deltas.data(),
                static_cast<size_t>(count) * sizeof(int16_t)
            );
        }
    }

    return compress_brotli(raw);
}

std::vector<double> decode_channel_blocks(
    const char* data,
    size_t size
) {
    std::string raw = decompress_brotli(data, size);
    if (raw.size() < 20) {
        return {};
    }

    size_t total_count = 0;
    size_t pos = 0;
    while (pos + 20 <= raw.size()) {
        uint32_t count = 0;
        std::memcpy(&count, &raw[pos + 16], sizeof(uint32_t));
        size_t block_bytes = 20 + static_cast<size_t>(count) * sizeof(int16_t);
        if (pos + block_bytes > raw.size()) break;
        total_count += count;
        pos += block_bytes;
    }

    std::vector<double> values;
    values.reserve(total_count);

    pos = 0;
    while (pos + 20 <= raw.size()) {
        double offset = 0.0;
        double scale = 1.0;
        uint32_t count = 0;
        std::memcpy(&offset, &raw[pos], sizeof(double));
        std::memcpy(&scale, &raw[pos + 8], sizeof(double));
        std::memcpy(&count, &raw[pos + 16], sizeof(uint32_t));
        size_t block_bytes = 20 + static_cast<size_t>(count) * sizeof(int16_t);
        if (pos + block_bytes > raw.size()) break;

        const char* delta_ptr = &raw[pos + 20];
        int64_t current_q = 0;
        for (uint32_t i = 0; i < count; ++i) {
            int16_t d = 0;
            std::memcpy(&d, delta_ptr + static_cast<size_t>(i) * sizeof(int16_t), sizeof(int16_t));
            if (d == -32768) {
                values.push_back(std::numeric_limits<double>::quiet_NaN());
            } else {
                current_q += static_cast<int64_t>(d);
                values.push_back(offset + static_cast<double>(current_q) * scale);
            }
        }
        pos += block_bytes;
    }

    return values;
}

std::string serve_brtc_channel(
    const std::string& brtc_path,
    uint64_t col_offset,
    uint64_t col_length,
    bool is_speed,
    bool should_smooth
) {
    if (col_length == 0) {
        return compress_brotli("");
    }
    std::ifstream file(brtc_path, std::ios::binary);
    if (!file.is_open()) {
        return compress_brotli("");
    }
    file.seekg(static_cast<std::streamoff>(col_offset), std::ios::beg);
    if (!file.good()) {
        return compress_brotli("");
    }
    std::string slice;
    slice.resize(static_cast<size_t>(col_length));
    file.read(&slice[0], static_cast<std::streamsize>(col_length));
    if (static_cast<uint64_t>(file.gcount()) != col_length) {
        return compress_brotli("");
    }

    if (!is_speed && !should_smooth) {
        return slice;
    }

    std::vector<double> values = decode_channel_blocks(slice.data(), slice.size());
    if (is_speed) {
        for (double& v : values) {
            if (!std::isnan(v)) {
                v *= 3.6;
            }
        }
    }
    if (should_smooth) {
        values = smooth_values(values);
    }
    return encode_channel_blocks(values.data(), values.size(), 0.0);
}

static inline double parse_iso_time_to_seconds(std::string_view sv) {
    // Formats: "YYYY-MM-DDTHH:MM:SS.sssZ" or "HH:MM:SS.sss"
    size_t t_pos = sv.find('T');
    if (t_pos != std::string_view::npos) {
        sv.remove_prefix(t_pos + 1);
    }
    if (!sv.empty() && sv.back() == 'Z') {
        sv.remove_suffix(1);
    }

    size_t c1 = sv.find(':');
    if (c1 == std::string_view::npos) return std::numeric_limits<double>::quiet_NaN();
    size_t c2 = sv.find(':', c1 + 1);
    if (c2 == std::string_view::npos) return std::numeric_limits<double>::quiet_NaN();

    std::string_view h_sv = sv.substr(0, c1);
    std::string_view m_sv = sv.substr(c1 + 1, c2 - c1 - 1);
    std::string_view s_sv = sv.substr(c2 + 1);

    int h = 0, m = 0;
    auto res_h = std::from_chars(h_sv.data(), h_sv.data() + h_sv.size(), h);
    auto res_m = std::from_chars(m_sv.data(), m_sv.data() + m_sv.size(), m);
    if (res_h.ec != std::errc() || res_m.ec != std::errc()) {
        return std::numeric_limits<double>::quiet_NaN();
    }

    double s = 0.0;
    auto res_s = std::from_chars(s_sv.data(), s_sv.data() + s_sv.size(), s);
    if (res_s.ec != std::errc()) {
        char* endptr = nullptr;
        std::string s_str(s_sv);
        s = std::strtod(s_str.c_str(), &endptr);
        if (endptr == s_str.c_str()) {
            return std::numeric_limits<double>::quiet_NaN();
        }
    }

    return static_cast<double>(h) * 3600.0 + static_cast<double>(m) * 60.0 + s;
}

std::string process_telemetry_channel(
    const std::string& csv_path,
    const std::string& channel_name,
    bool should_smooth,
    double ref_lat,
    double ref_lon,
    double max_dist_m,
    bool has_ref
) {
    std::string empty_payload = compress_brotli("");

    std::ifstream file(csv_path, std::ios::binary);
    if (!file.is_open()) {
        return empty_payload;
    }

    std::string line;
    bool found_blank = false;
    // Skip metadata rows up to blank line
    while (std::getline(file, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        std::string_view sv = trim(line);
        if (sv.empty()) {
            found_blank = true;
            break;
        }
    }

    if (!found_blank) {
        return empty_payload;
    }

    // Next non-empty line is header
    if (!std::getline(file, line)) {
        return empty_payload;
    }
    if (!line.empty() && line.back() == '\r') line.pop_back();

    std::vector<std::string> headers;
    size_t start = 0;
    for (size_t i = 0; i <= line.size(); ++i) {
        if (i == line.size() || line[i] == ',') {
            std::string_view h = trim(std::string_view(line.data() + start, i - start));
            headers.emplace_back(h);
            start = i + 1;
        }
    }

    int time_idx = -1, lat_idx = -1, lon_idx = -1, lap_idx = -1, col_idx = -1;
    for (size_t i = 0; i < headers.size(); ++i) {
        if (headers[i] == "Time") time_idx = static_cast<int>(i);
        else if (headers[i] == "Latitude") lat_idx = static_cast<int>(i);
        else if (headers[i] == "Longitude") lon_idx = static_cast<int>(i);
        else if (headers[i] == "Lap") lap_idx = static_cast<int>(i);

        if (headers[i] == channel_name) col_idx = static_cast<int>(i);
    }

    // If track reference is not provided, compute median coordinates from the data rows
    if (!has_ref && lat_idx >= 0 && lon_idx >= 0) {
        std::vector<double> sample_lats;
        std::vector<double> sample_lons;
        sample_lats.reserve(5000);
        sample_lons.reserve(5000);

        std::string sample_line;
        std::streampos data_pos = file.tellg();
        while (std::getline(file, sample_line)) {
            if (!sample_line.empty() && sample_line.back() == '\r') sample_line.pop_back();
            if (sample_line.empty()) continue;

            size_t curr = 0;
            int col = 0;
            std::string_view s_lat, s_lon;
            for (size_t i = 0; i <= sample_line.size(); ++i) {
                if (i == sample_line.size() || sample_line[i] == ',') {
                    if (col == lat_idx) s_lat = trim(std::string_view(sample_line.data() + curr, i - curr));
                    else if (col == lon_idx) s_lon = trim(std::string_view(sample_line.data() + curr, i - curr));
                    curr = i + 1;
                    col++;
                    if (col > std::max(lat_idx, lon_idx)) break;
                }
            }
            if (!s_lat.empty() && !s_lon.empty()) {
                double l1 = 0.0, l2 = 0.0;
                auto r1 = std::from_chars(s_lat.data(), s_lat.data() + s_lat.size(), l1);
                auto r2 = std::from_chars(s_lon.data(), s_lon.data() + s_lon.size(), l2);
                if (r1.ec == std::errc() && r2.ec == std::errc()) {
                    if (!std::isnan(l1) && !std::isnan(l2) && !(l1 == 0.0 && l2 == 0.0) &&
                        l1 >= -90.0 && l1 <= 90.0 && l2 >= -180.0 && l2 <= 180.0) {
                        sample_lats.push_back(l1);
                        sample_lons.push_back(l2);
                    }
                }
            }
        }
        if (!sample_lats.empty()) {
            size_t mid = sample_lats.size() / 2;
            std::nth_element(sample_lats.begin(), sample_lats.begin() + mid, sample_lats.end());
            std::nth_element(sample_lons.begin(), sample_lons.begin() + mid, sample_lons.end());
            ref_lat = sample_lats[mid];
            ref_lon = sample_lons[mid];
            max_dist_m = 10000.0;
            has_ref = true;
        }
        // Rewind back to start of data rows
        file.clear();
        file.seekg(data_pos);
    }

    bool is_time = (channel_name == "Time");
    std::string ch_lower = to_lower(channel_name);
    bool is_speed = (ch_lower == "speed");

    std::vector<double> values;
    values.reserve(200000);

    std::vector<std::string_view> row_tokens;
    row_tokens.reserve(headers.size());

    while (std::getline(file, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (line.empty()) continue;

        row_tokens.clear();
        const char* p = line.data();
        const char* end = p + line.size();
        const char* token_start = p;
        while (p <= end) {
            if (p == end || *p == ',') {
                row_tokens.emplace_back(token_start, p - token_start);
                token_start = p + 1;
            }
            ++p;
        }

        if (row_tokens.size() < headers.size()) continue;

        // Row validation exactly matching parse_telemetry_csv
        std::string_view time_sv = (time_idx >= 0) ? trim(row_tokens[time_idx]) : std::string_view();
        std::string_view lat_sv = (lat_idx >= 0) ? trim(row_tokens[lat_idx]) : std::string_view();
        std::string_view lon_sv = (lon_idx >= 0) ? trim(row_tokens[lon_idx]) : std::string_view();
        std::string_view lap_sv = (lap_idx >= 0) ? trim(row_tokens[lap_idx]) : std::string_view();

        if (time_sv.empty() || lat_sv.empty() || lon_sv.empty() || lap_sv.empty()) continue;

        double f_lat = 0.0, f_lon = 0.0;
        auto res_lat = std::from_chars(lat_sv.data(), lat_sv.data() + lat_sv.size(), f_lat);
        if (res_lat.ec != std::errc()) {
            char* endptr = nullptr;
            f_lat = std::strtod(lat_sv.data(), &endptr);
            if (endptr == lat_sv.data()) continue;
        }

        auto res_lon = std::from_chars(lon_sv.data(), lon_sv.data() + lon_sv.size(), f_lon);
        if (res_lon.ec != std::errc()) {
            char* endptr = nullptr;
            f_lon = std::strtod(lon_sv.data(), &endptr);
            if (endptr == lon_sv.data()) continue;
        }

        if (!is_coordinate_within_bounds(f_lat, f_lon, ref_lat, ref_lon, max_dist_m, has_ref)) continue;

        int lap_val = 0;
        auto res_lap = std::from_chars(lap_sv.data(), lap_sv.data() + lap_sv.size(), lap_val);
        if (res_lap.ec != std::errc()) {
            char* endptr = nullptr;
            lap_val = static_cast<int>(std::strtol(lap_sv.data(), &endptr, 10));
            if (endptr == lap_sv.data()) continue;
        }

        if (is_time) {
            values.push_back(parse_iso_time_to_seconds(time_sv));
        } else if (col_idx >= 0) {
            std::string_view val_sv = trim(row_tokens[col_idx]);
            if (val_sv.empty()) {
                values.push_back(std::numeric_limits<double>::quiet_NaN());
            } else {
                double val = 0.0;
                auto res_val = std::from_chars(val_sv.data(), val_sv.data() + val_sv.size(), val);
                if (res_val.ec != std::errc()) {
                    char* endptr = nullptr;
                    val = std::strtod(val_sv.data(), &endptr);
                    if (endptr == val_sv.data()) {
                        values.push_back(std::numeric_limits<double>::quiet_NaN());
                        continue;
                    }
                }
                if (is_speed) val *= 3.6;
                values.push_back(val);
            }
        } else {
            values.push_back(std::numeric_limits<double>::quiet_NaN());
        }
    }

    if (should_smooth) {
        values = smooth_values(values);
    }

    return encode_channel_blocks(values.data(), values.size(), is_time ? 0.0001 : 0.0);
}

namespace {

struct SegGeom {
    double ax;
    double ay;
    double vx;
    double vy;
    double inv_len2;
};

struct SegMeta {
    double len;
    double tx;
    double ty;
    double s0;
    double ds;
    double eu0;
    double eu_len;
};

struct MatchCandidate {
    double d;
    double s;
    double eu;
    double tx;
    double ty;
    size_t seg_idx;
};

static inline double wrap_period(double val, double period) {
    if (!(period > 0.0) || !std::isfinite(val)) return 0.0;
    double w = std::fmod(val, period);
    if (w < 0.0) w += period;
    if (w >= period) w = 0.0;
    return w;
}

static inline double fast_wrap_period(double val, double period) {
    if (val >= period) val -= period;
    if (val < 0.0 || val >= period) {
        return wrap_period(val, period);
    }
    return val;
}

static inline double circ_diff(double a, double b, double period) {
    double d = a - b;
    double half = 0.5 * period;
    if (d > half) d -= period;
    else if (d < -half) d += period;
    return d;
}

static inline double project_seg_d2(
    const SegGeom& g,
    double x,
    double y,
    double& t_out
) {
    double dx0 = x - g.ax;
    double dy0 = y - g.ay;
    double t = (dx0 * g.vx + dy0 * g.vy) * g.inv_len2;
    t = (t < 0.0) ? 0.0 : ((t > 1.0) ? 1.0 : t);
    t_out = t;
    double ex = dx0 - t * g.vx;
    double ey = dy0 - t * g.vy;
    return ex * ex + ey * ey;
}

static inline MatchCandidate materialize_candidate(
    size_t k,
    double d2,
    double t,
    const SegMeta& m,
    double lap_length,
    double euclid_total
) {
    double d = std::sqrt(d2);
    double s = fast_wrap_period(m.s0 + t * m.ds, lap_length);
    double eu = fast_wrap_period(m.eu0 + t * m.eu_len, euclid_total);
    return MatchCandidate{d, s, eu, m.tx, m.ty, k};
}

static std::vector<int> detect_lap_crossings_from_distances(
    const std::vector<double>& lap_distance_m,
    double lap_length
) {
    size_t N = lap_distance_m.size();
    std::vector<int> lap_col(N, 1);
    if (N == 0 || !(lap_length > 0.0)) return lap_col;

    int wrap_count = 0;
    int max_wrap = 0;
    int cur_lap = 1;
    bool has_prev = false;
    double prev_s = 0.0;
    const double sf_back_zone = std::min(50.0, 0.1 * lap_length);

    for (size_t i = 0; i < N; ++i) {
        double s = lap_distance_m[i];
        if (std::isnan(s)) {
            lap_col[i] = cur_lap;
            continue;
        }
        if (has_prev) {
            if (s - prev_s < -0.5 * lap_length) {
                wrap_count++;
            } else if (s - prev_s > 0.5 * lap_length && (prev_s + (lap_length - s)) <= sf_back_zone) {
                wrap_count--;
            }
            if (wrap_count > max_wrap) {
                max_wrap = wrap_count;
                cur_lap++;
            }
        }
        lap_col[i] = cur_lap;
        prev_s = s;
        has_prev = true;
    }

    return lap_col;
}

static std::vector<double> viterbi_match_distances(
    const double* lat_arr,
    const double* lon_arr,
    size_t N,
    const double* cl_lat,
    const double* cl_lon,
    const double* cl_dist,
    size_t M,
    double lap_length
) {
    std::vector<double> lap_distance_m(N, std::numeric_limits<double>::quiet_NaN());
    if (N == 0 || M == 0) return lap_distance_m;

    if (!(lap_length > 0.0) || !std::isfinite(lap_length)) {
        double last_d = cl_dist[M - 1];
        lap_length = (std::isfinite(last_d) && last_d > 0.0) ? last_d : 1.0;
    }

    if (M == 1) {
        double s_single = wrap_period(cl_dist[0], lap_length);
        for (size_t i = 0; i < N; ++i) {
            if (!std::isnan(lat_arr[i]) && !std::isnan(lon_arr[i])) {
                lap_distance_m[i] = s_single;
            }
        }
        return lap_distance_m;
    }

    std::vector<size_t> valid_idxs;
    valid_idxs.reserve(N);
    for (size_t i = 0; i < N; ++i) {
        if (!std::isnan(lat_arr[i]) && !std::isnan(lon_arr[i])) {
            valid_idxs.push_back(i);
        }
    }
    size_t NV = valid_idxs.size();
    if (NV == 0) return lap_distance_m;

    double sum_lat = 0.0;
    for (size_t c = 0; c < M; ++c) sum_lat += cl_lat[c];
    double avg_lat = sum_lat / static_cast<double>(M);
    double lat0 = cl_lat[0];
    double lon0 = cl_lon[0];
    constexpr double m_lat = 111320.0;
    double m_lon = 111320.0 * std::cos(avg_lat * (std::numbers::pi / 180.0));

    std::vector<double> cx(M), cy(M);
    for (size_t c = 0; c < M; ++c) {
        cx[c] = (cl_lon[c] - lon0) * m_lon;
        cy[c] = (cl_lat[c] - lat0) * m_lat;
    }

    std::vector<double> vpx(NV), vpy(NV);
    for (size_t vi = 0; vi < NV; ++vi) {
        size_t i = valid_idxs[vi];
        vpx[vi] = (lon_arr[i] - lon0) * m_lon;
        vpy[vi] = (lat_arr[i] - lat0) * m_lat;
    }

    std::vector<SegGeom> seg_geom;
    std::vector<SegMeta> seg_meta;
    seg_geom.reserve(M);
    seg_meta.reserve(M);
    double euclid_acc = 0.0;
    for (size_t c = 0; c < M; ++c) {
        size_t cn = (c + 1) % M;
        double ax = cx[c], ay = cy[c];
        double vx = cx[cn] - ax;
        double vy = cy[cn] - ay;
        double len2 = vx * vx + vy * vy;
        double L = std::sqrt(len2);
        double s0 = cl_dist[c];
        double ds = (cn > c) ? (cl_dist[cn] - s0) : (lap_length - s0);

        if (c == M - 1 && (L < 1e-6 || ds <= 1e-6)) {
            continue;
        }
        if (L < 1e-9 && ds <= 1e-9) {
            continue;
        }

        double inv_len2 = (len2 > 1e-12) ? (1.0 / len2) : 0.0;
        double tx = (L > 1e-9) ? (vx / L) : 1.0;
        double ty = (L > 1e-9) ? (vy / L) : 0.0;
        seg_geom.push_back(SegGeom{ax, ay, vx, vy, inv_len2});
        seg_meta.push_back(SegMeta{L, tx, ty, s0, ds, euclid_acc, L});
        euclid_acc += L;
    }

    size_t S = seg_geom.size();
    double euclid_total = euclid_acc;
    if (S == 0 || euclid_total <= 1e-6) {
        double s_single = wrap_period(cl_dist[0], lap_length);
        for (size_t vi = 0; vi < NV; ++vi) {
            lap_distance_m[valid_idxs[vi]] = s_single;
        }
        return lap_distance_m;
    }

    // Build flat 2D CSR spatial grid for fast O(1) candidate lookup on larger tracks
    double min_x = std::numeric_limits<double>::infinity();
    double max_x = -std::numeric_limits<double>::infinity();
    double min_y = std::numeric_limits<double>::infinity();
    double max_y = -std::numeric_limits<double>::infinity();
    std::vector<double> seg_lens(S);
    for (size_t k = 0; k < S; ++k) {
        const auto& g = seg_geom[k];
        seg_lens[k] = seg_meta[k].len;
        double bx = g.ax + g.vx;
        double by = g.ay + g.vy;
        min_x = std::min({min_x, g.ax, bx});
        max_x = std::max({max_x, g.ax, bx});
        min_y = std::min({min_y, g.ay, by});
        max_y = std::max({max_y, g.ay, by});
    }
    std::nth_element(seg_lens.begin(), seg_lens.begin() + (S / 2), seg_lens.end());
    double median_seg_len = seg_lens[S / 2];
    double cell_size = std::max(8.0, median_seg_len * 2.0);
    double inv_cell = 1.0 / cell_size;

    bool use_grid = false;
    int nx = 0;
    int ny = 0;
    std::vector<uint32_t> cell_offsets;
    std::vector<uint32_t> cell_segs;

    if (S > 64) {
        double nx_d = std::floor((max_x - min_x) * inv_cell) + 1.0;
        double ny_d = std::floor((max_y - min_y) * inv_cell) + 1.0;
        if (nx_d >= 1.0 && ny_d >= 1.0 && nx_d <= 1000000.0 && ny_d <= 1000000.0) {
            uint64_t n_cells = static_cast<uint64_t>(nx_d) * static_cast<uint64_t>(ny_d);
            if (n_cells <= 4000000ULL) {
                nx = static_cast<int>(nx_d);
                ny = static_cast<int>(ny_d);
                uint64_t total_refs = 0;
                std::vector<uint32_t> counts(static_cast<size_t>(n_cells), 0);
                bool refs_ok = true;
                for (size_t k = 0; k < S; ++k) {
                    const auto& g = seg_geom[k];
                    double bx = g.ax + g.vx;
                    double by = g.ay + g.vy;
                    int gx0 = std::clamp(static_cast<int>(std::floor((std::min(g.ax, bx) - min_x) * inv_cell)), 0, nx - 1);
                    int gx1 = std::clamp(static_cast<int>(std::floor((std::max(g.ax, bx) - min_x) * inv_cell)), 0, nx - 1);
                    int gy0 = std::clamp(static_cast<int>(std::floor((std::min(g.ay, by) - min_y) * inv_cell)), 0, ny - 1);
                    int gy1 = std::clamp(static_cast<int>(std::floor((std::max(g.ay, by) - min_y) * inv_cell)), 0, ny - 1);
                    uint64_t box_cells = static_cast<uint64_t>(gx1 - gx0 + 1) * static_cast<uint64_t>(gy1 - gy0 + 1);
                    total_refs += box_cells;
                    if (total_refs > 16000000ULL) {
                        refs_ok = false;
                        break;
                    }
                    for (int gx = gx0; gx <= gx1; ++gx) {
                        for (int gy = gy0; gy <= gy1; ++gy) {
                            counts[static_cast<size_t>(gy) * static_cast<size_t>(nx) + static_cast<size_t>(gx)]++;
                        }
                    }
                }
                if (refs_ok) {
                    cell_offsets.resize(static_cast<size_t>(n_cells) + 1, 0);
                    for (size_t c = 0; c < static_cast<size_t>(n_cells); ++c) {
                        cell_offsets[c + 1] = cell_offsets[c] + counts[c];
                    }
                    cell_segs.resize(cell_offsets[static_cast<size_t>(n_cells)]);
                    std::fill(counts.begin(), counts.end(), 0);
                    for (size_t k = 0; k < S; ++k) {
                        const auto& g = seg_geom[k];
                        double bx = g.ax + g.vx;
                        double by = g.ay + g.vy;
                        int gx0 = std::clamp(static_cast<int>(std::floor((std::min(g.ax, bx) - min_x) * inv_cell)), 0, nx - 1);
                        int gx1 = std::clamp(static_cast<int>(std::floor((std::max(g.ax, bx) - min_x) * inv_cell)), 0, nx - 1);
                        int gy0 = std::clamp(static_cast<int>(std::floor((std::min(g.ay, by) - min_y) * inv_cell)), 0, ny - 1);
                        int gy1 = std::clamp(static_cast<int>(std::floor((std::max(g.ay, by) - min_y) * inv_cell)), 0, ny - 1);
                        for (int gx = gx0; gx <= gx1; ++gx) {
                            for (int gy = gy0; gy <= gy1; ++gy) {
                                size_t cell = static_cast<size_t>(gy) * static_cast<size_t>(nx) + static_cast<size_t>(gx);
                                cell_segs[cell_offsets[cell] + counts[cell]++] = static_cast<uint32_t>(k);
                            }
                        }
                    }
                    use_grid = true;
                }
            }
        }
    }

    // Precompute local travel unit vectors over a >= 1.5 m baseline (squared distance avoids std::hypot)
    std::vector<double> ux(NV, 0.0), uy(NV, 0.0);
    std::vector<uint8_t> has_h(NV, 0);
    for (size_t vi = 0; vi < NV; ++vi) {
        size_t ib = vi;
        for (size_t step = 1; step <= 50 && vi >= step; ++step) {
            size_t j = vi - step;
            double sdx = vpx[j + 1] - vpx[j];
            double sdy = vpy[j + 1] - vpy[j];
            if (sdx * sdx + sdy * sdy > 400.0) break;
            ib = j;
            double bdx = vpx[vi] - vpx[ib];
            double bdy = vpy[vi] - vpy[ib];
            if (bdx * bdx + bdy * bdy >= 2.25) break;
        }
        size_t ifw = vi;
        for (size_t step = 1; step <= 50 && vi + step < NV; ++step) {
            size_t j = vi + step;
            double sdx = vpx[j] - vpx[j - 1];
            double sdy = vpy[j] - vpy[j - 1];
            if (sdx * sdx + sdy * sdy > 400.0) break;
            ifw = j;
            double fdx = vpx[ifw] - vpx[vi];
            double fdy = vpy[ifw] - vpy[vi];
            if (fdx * fdx + fdy * fdy >= 2.25) break;
        }
        double ddx = vpx[ifw] - vpx[ib];
        double ddy = vpy[ifw] - vpy[ib];
        double norm2 = ddx * ddx + ddy * ddy;
        if (norm2 >= 1.0) {
            double inv_norm = 1.0 / std::sqrt(norm2);
            ux[vi] = ddx * inv_norm;
            uy[vi] = ddy * inv_norm;
            has_h[vi] = 1;
        }
    }

    // Reusable per-point buffers
    std::vector<uint32_t> visited_stamp(S, 0);
    uint32_t stamp = 0;
    std::vector<double> eval_d2(S, 0.0);
    std::vector<double> eval_t(S, 0.0);
    std::vector<size_t> eval_list;
    eval_list.reserve(S);
    std::vector<MatchCandidate> lmins, curr_cands, prev_cands;
    lmins.reserve(32);
    curr_cands.reserve(16);
    prev_cands.reserve(16);

    std::vector<double> curr_costs, prev_costs;
    curr_costs.reserve(16);
    prev_costs.reserve(16);

    // Flat DP backtrack storage
    std::vector<size_t> cand_offsets(NV, 0);
    std::vector<double> cand_s;
    std::vector<uint16_t> backptrs;
    cand_s.reserve(NV * 2);
    backptrs.reserve(NV * 2);

    const double W_merge = std::min(8.0, 0.1 * euclid_total);
    const double cell_size2 = cell_size * cell_size;
    const double cell_size2_2x = (2.0 * cell_size) * (2.0 * cell_size);
    const SegGeom* geom_ptr = seg_geom.data();
    const uint32_t* offsets_ptr = cell_offsets.data();
    const uint32_t* segs_ptr = cell_segs.data();

    for (size_t vi = 0; vi < NV; ++vi) {
        double x = vpx[vi];
        double y = vpy[vi];
        double dp = 0.0;
        if (vi > 0) {
            double sdx = x - vpx[vi - 1];
            double sdy = y - vpy[vi - 1];
            dp = std::sqrt(sdx * sdx + sdy * sdy);
        }

        if (vi > 0 && x == vpx[vi - 1] && y == vpy[vi - 1]) {
            curr_cands = prev_cands;
        } else {
            if (stamp == std::numeric_limits<uint32_t>::max()) {
                std::fill(visited_stamp.begin(), visited_stamp.end(), 0);
                stamp = 0;
            }
            ++stamp;
            eval_list.clear();

            double min_d2 = std::numeric_limits<double>::infinity();
            size_t best_k = 0;

            auto scan_grid_radius = [&](int radius) {
                double gx_d = std::floor((x - min_x) * inv_cell);
                double gy_d = std::floor((y - min_y) * inv_cell);
                double r_d = static_cast<double>(radius);
                if (gx_d >= -r_d && gx_d <= static_cast<double>(nx - 1) + r_d &&
                    gy_d >= -r_d && gy_d <= static_cast<double>(ny - 1) + r_d) {
                    int gx = static_cast<int>(gx_d);
                    int gy = static_cast<int>(gy_d);
                    int cx0 = std::max(0, gx - radius);
                    int cx1 = std::min(nx - 1, gx + radius);
                    int cy0 = std::max(0, gy - radius);
                    int cy1 = std::min(ny - 1, gy + radius);
                    for (int cy_i = cy0; cy_i <= cy1; ++cy_i) {
                        size_t row_base = static_cast<size_t>(cy_i) * static_cast<size_t>(nx);
                        for (int cx_i = cx0; cx_i <= cx1; ++cx_i) {
                            size_t cell = row_base + static_cast<size_t>(cx_i);
                            uint32_t begin = offsets_ptr[cell];
                            uint32_t end = offsets_ptr[cell + 1];
                            for (uint32_t idx = begin; idx < end; ++idx) {
                                size_t k = segs_ptr[idx];
                                if (visited_stamp[k] == stamp) continue;
                                visited_stamp[k] = stamp;
                                double t_val = 0.0;
                                double d2 = project_seg_d2(geom_ptr[k], x, y, t_val);
                                eval_d2[k] = d2;
                                eval_t[k] = t_val;
                                eval_list.push_back(k);
                                if (d2 < min_d2) {
                                    min_d2 = d2;
                                    best_k = k;
                                }
                            }
                        }
                    }
                }
            };

            if (use_grid) {
                scan_grid_radius(1);
                if (!eval_list.empty() && min_d2 > cell_size2) {
                    scan_grid_radius(2);
                }
            }

            if (!use_grid || eval_list.empty() || min_d2 > cell_size2_2x) {
                for (size_t k = 0; k < S; ++k) {
                    if (visited_stamp[k] == stamp) continue;
                    visited_stamp[k] = stamp;
                    double t_val = 0.0;
                    double d2 = project_seg_d2(geom_ptr[k], x, y, t_val);
                    eval_d2[k] = d2;
                    eval_t[k] = t_val;
                    eval_list.push_back(k);
                    if (d2 < min_d2) {
                        min_d2 = d2;
                        best_k = k;
                    }
                }
            }

            // Keep true local minima along the track polyline within min_d + 25 m
            lmins.clear();
            double min_d = std::sqrt(min_d2);
            double d_cap2 = (min_d + 25.0) * (min_d + 25.0);
            double tmp_t = 0.0;
            for (size_t k : eval_list) {
                double d2 = eval_d2[k];
                if (d2 > d_cap2) continue;
                size_t kp = (k + S - 1) % S;
                size_t kn = (k + 1) % S;
                double dp_n2 = (visited_stamp[kp] == stamp)
                    ? eval_d2[kp]
                    : project_seg_d2(geom_ptr[kp], x, y, tmp_t);
                double dn_n2 = (visited_stamp[kn] == stamp)
                    ? eval_d2[kn]
                    : project_seg_d2(geom_ptr[kn], x, y, tmp_t);
                double tol = 1e-9 * (1.0 + d2);
                if (d2 <= dp_n2 + tol && d2 <= dn_n2 + tol) {
                    lmins.push_back(materialize_candidate(
                        k, d2, eval_t[k], seg_meta[k], lap_length, euclid_total
                    ));
                }
            }
            std::sort(lmins.begin(), lmins.end(), [](const MatchCandidate& a, const MatchCandidate& b) {
                return a.d < b.d;
            });

            curr_cands.clear();
            for (const auto& r : lmins) {
                bool too_close = false;
                for (const auto& ch : curr_cands) {
                    if (std::abs(circ_diff(r.eu, ch.eu, euclid_total)) < W_merge) {
                        too_close = true;
                        break;
                    }
                }
                if (!too_close) {
                    curr_cands.push_back(r);
                    if (curr_cands.size() >= 6) break;
                }
            }
            if (curr_cands.empty()) {
                curr_cands.push_back(materialize_candidate(
                    best_k, eval_d2[best_k], eval_t[best_k], seg_meta[best_k], lap_length, euclid_total
                ));
            }

            // Ensure local continuation from each previous branch when step is physical
            if (!prev_cands.empty() && dp < 50.0) {
                double win = std::max(15.0, 2.5 * dp);
                for (const auto& pc : prev_cands) {
                    if (curr_cands.size() >= 12) break;
                    bool covered = false;
                    for (const auto& ch : curr_cands) {
                        if (std::abs(circ_diff(pc.eu, ch.eu, euclid_total)) < W_merge) {
                            covered = true;
                            break;
                        }
                    }
                    if (covered) continue;

                    bool has_best_r = false;
                    double best_r_d2 = std::numeric_limits<double>::infinity();
                    double best_r_t = 0.0;
                    size_t best_r_k = 0;
                    for (int dir : {-1, 1}) {
                        size_t cur = pc.seg_idx;
                        for (size_t steps = 0; steps < S; ++steps) {
                            double d2_cur = 0.0;
                            double t_cur = 0.0;
                            if (visited_stamp[cur] == stamp) {
                                d2_cur = eval_d2[cur];
                                t_cur = eval_t[cur];
                            } else {
                                d2_cur = project_seg_d2(geom_ptr[cur], x, y, t_cur);
                            }
                            if (!has_best_r || d2_cur < best_r_d2) {
                                best_r_d2 = d2_cur;
                                best_r_t = t_cur;
                                best_r_k = cur;
                                has_best_r = true;
                            }
                            if (steps > 0 && std::abs(circ_diff(seg_meta[cur].eu0, pc.eu, euclid_total)) > win) {
                                break;
                            }
                            cur = (dir < 0) ? ((cur + S - 1) % S) : ((cur + 1) % S);
                        }
                    }

                    if (has_best_r) {
                        MatchCandidate best_r = materialize_candidate(
                            best_r_k, best_r_d2, best_r_t, seg_meta[best_r_k], lap_length, euclid_total
                        );
                        bool too_close = false;
                        for (const auto& ch : curr_cands) {
                            if (std::abs(circ_diff(best_r.eu, ch.eu, euclid_total)) < W_merge) {
                                too_close = true;
                                break;
                            }
                        }
                        if (!too_close) {
                            curr_cands.push_back(best_r);
                        }
                    }
                }
            }
        }

        // Viterbi emission + transition DP step
        double w = (vi == 0) ? 1.0 : std::clamp(dp, 0.05, 10.0);
        curr_costs.resize(curr_cands.size());
        cand_offsets[vi] = cand_s.size();

        double min_cost = std::numeric_limits<double>::infinity();
        const double allow = 2.0 * dp + 3.0;

        for (size_t ci = 0; ci < curr_cands.size(); ++ci) {
            const auto& c = curr_cands[ci];
            double e = c.d;
            if (has_h[vi]) {
                double ca = ux[vi] * c.tx + uy[vi] * c.ty;
                e += 3.0 * (1.0 - std::abs(ca)) + (ca < 0.0 ? 1.5 * (-ca) : 0.0);
            }
            e *= w;

            double tot_cost = e;
            uint16_t bp = 0;
            if (vi > 0) {
                double best_prev = std::numeric_limits<double>::infinity();
                for (size_t pi = 0; pi < prev_cands.size(); ++pi) {
                    double ds = std::abs(circ_diff(c.eu, prev_cands[pi].eu, euclid_total));
                    double ex = ds - allow;
                    double tc = 0.0;
                    if (ex > 0.0) {
                        tc = (ex <= 150.0) ? (4.0 * ex) : (600.0 + 0.5 * (ex - 150.0));
                    }
                    double tot = prev_costs[pi] + tc;
                    if (tot < best_prev) {
                        best_prev = tot;
                        bp = static_cast<uint16_t>(pi);
                    }
                }
                tot_cost += best_prev;
            }

            curr_costs[ci] = tot_cost;
            if (tot_cost < min_cost) min_cost = tot_cost;
            cand_s.push_back(c.s);
            backptrs.push_back(bp);
        }

        if (vi > 0 && std::isfinite(min_cost)) {
            for (double& cost : curr_costs) {
                cost -= min_cost;
            }
        }

        prev_cands.swap(curr_cands);
        prev_costs.swap(curr_costs);
    }

    // Backtrack optimal path
    size_t best_idx = 0;
    double best_final = std::numeric_limits<double>::infinity();
    for (size_t ci = 0; ci < prev_costs.size(); ++ci) {
        if (prev_costs[ci] < best_final) {
            best_final = prev_costs[ci];
            best_idx = ci;
        }
    }

    size_t idx = best_idx;
    for (size_t rev = NV; rev > 0; --rev) {
        size_t vi = rev - 1;
        size_t off = cand_offsets[vi] + idx;
        lap_distance_m[valid_idxs[vi]] = cand_s[off];
        idx = backptrs[off];
    }

    return lap_distance_m;
}

} // namespace

TrackMatchResult match_track_laps_and_distances(
    const double* lat_arr,
    const double* lon_arr,
    size_t N,
    const double* cl_lat,
    const double* cl_lon,
    const double* cl_dist,
    size_t M,
    double lap_length
) {
    TrackMatchResult res;
    res.lap_distance_m = viterbi_match_distances(
        lat_arr, lon_arr, N, cl_lat, cl_lon, cl_dist, M, lap_length
    );
    double effective_ll = lap_length;
    if ((!(effective_ll > 0.0) || !std::isfinite(effective_ll)) && M > 0) {
        double last_d = cl_dist[M - 1];
        effective_ll = (std::isfinite(last_d) && last_d > 0.0) ? last_d : 1.0;
    }
    res.lap_col = detect_lap_crossings_from_distances(res.lap_distance_m, effective_ll);
    return res;
}

std::vector<int> detect_lap_crossings(
    const double* lat_arr,
    const double* lon_arr,
    size_t N,
    const double* cl_lat,
    const double* cl_lon,
    const double* cl_dist,
    size_t M,
    double lap_length
) {
    return match_track_laps_and_distances(
        lat_arr, lon_arr, N, cl_lat, cl_lon, cl_dist, M, lap_length
    ).lap_col;
}

std::vector<double> interpolate_lap_distances(
    const double* lat_arr,
    const double* lon_arr,
    const int* lap_col,
    size_t N,
    const double* cl_lat,
    const double* cl_lon,
    const double* cl_dist,
    size_t M,
    double lap_length
) {
    (void)lap_col;
    return viterbi_match_distances(
        lat_arr, lon_arr, N, cl_lat, cl_lon, cl_dist, M, lap_length
    );
}

} // namespace telemetry
