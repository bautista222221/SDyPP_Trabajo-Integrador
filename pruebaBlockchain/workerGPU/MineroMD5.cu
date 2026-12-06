#include <algorithm>
#include <chrono>
#include <climits>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>

#include <cuda_runtime.h>
#include <device_launch_parameters.h>

#include "json.hpp"

using json = nlohmann::json;

// --- Helper para errores CUDA ---
template <typename T>
void cudaCheck(T result, const char* call, const char* file, int line) {
    if (result != cudaSuccess) {
        std::cerr << "[CUDA ERROR] " << cudaGetErrorString(result)
                  << " in " << call << " at " << file << ":" << line << std::endl;
        std::exit(EXIT_FAILURE);
    }
}
#define CUDA_CHECK(x) cudaCheck((x), #x, __FILE__, __LINE__)

enum { MD5_DIGEST_LENGTH = 16, MAX_ULL_STR = 24, MAX_TARGET_NIBBLES = 32 };

typedef unsigned int uint32;
typedef unsigned long long uint64;

#define F(x, y, z) (((x) & (y)) | ((~x) & (z)))
#define G(x, y, z) (((x) & (z)) | ((y) & (~z)))
#define H(x, y, z) ((x) ^ (y) ^ (z))
#define I(x, y, z) ((y) ^ ((x) | (~z)))
#define ROTATE_LEFT(x, n) (((x) << (n)) | ((x) >> (32 - (n))))

#define S11 7
#define S12 12
#define S13 17
#define S14 22
#define S21 5
#define S22 9
#define S23 14
#define S24 20
#define S31 4
#define S32 11
#define S33 16
#define S34 23
#define S41 6
#define S42 10
#define S43 15
#define S44 21

#define FF(a, b, c, d, x, s, ac) { \
  (a) += F((b), (c), (d)) + (x) + (uint32)(ac); \
  (a) = ROTATE_LEFT((a), (s)); \
  (a) += (b); \
}
#define GG(a, b, c, d, x, s, ac) { \
  (a) += G((b), (c), (d)) + (x) + (uint32)(ac); \
  (a) = ROTATE_LEFT((a), (s)); \
  (a) += (b); \
}
#define HH(a, b, c, d, x, s, ac) { \
  (a) += H((b), (c), (d)) + (x) + (uint32)(ac); \
  (a) = ROTATE_LEFT((a), (s)); \
  (a) += (b); \
}
#define II(a, b, c, d, x, s, ac) { \
  (a) += I((b), (c), (d)) + (x) + (uint32)(ac); \
  (a) = ROTATE_LEFT((a), (s)); \
  (a) += (b); \
}

__device__ static __forceinline__ uint32 bytes_to_uint32(const unsigned char* bytes) {
    return ((uint32)bytes[0]) |
           ((uint32)bytes[1] << 8) |
           ((uint32)bytes[2] << 16) |
           ((uint32)bytes[3] << 24);
}

__device__ static __forceinline__ void uint32_to_bytes(uint32 val, unsigned char* bytes) {
    bytes[0] = (unsigned char)(val & 0xFF);
    bytes[1] = (unsigned char)((val >> 8) & 0xFF);
    bytes[2] = (unsigned char)((val >> 16) & 0xFF);
    bytes[3] = (unsigned char)((val >> 24) & 0xFF);
}

// Contexto MD5 en streaming (~96 bytes por hilo en lugar de 128 KB)
struct MD5Ctx {
    uint32 state[4];
    uint64 bitlen;
    unsigned char buffer[64];
    int buflen;
};

__device__ void md5_transform(uint32 state[4], const unsigned char block[64]) {
    uint32 M[16];
    for (int j = 0; j < 16; ++j) {
        M[j] = bytes_to_uint32(&block[j * 4]);
    }

    uint32 a = state[0];
    uint32 b = state[1];
    uint32 c = state[2];
    uint32 d = state[3];

    // Ronda 1
    FF(a, b, c, d, M[0],  S11, 0xD76AA478);
    FF(d, a, b, c, M[1],  S12, 0xE8C7B756);
    FF(c, d, a, b, M[2],  S13, 0x242070DB);
    FF(b, c, d, a, M[3],  S14, 0xC1BDCEEE);
    FF(a, b, c, d, M[4],  S11, 0xF57C0FAF);
    FF(d, a, b, c, M[5],  S12, 0x4787C62A);
    FF(c, d, a, b, M[6],  S13, 0xA8304613);
    FF(b, c, d, a, M[7],  S14, 0xFD469501);
    FF(a, b, c, d, M[8],  S11, 0x698098D8);
    FF(d, a, b, c, M[9],  S12, 0x8B44F7AF);
    FF(c, d, a, b, M[10], S13, 0xFFFF5BB1);
    FF(b, c, d, a, M[11], S14, 0x895CD7BE);
    FF(a, b, c, d, M[12], S11, 0x6B901122);
    FF(d, a, b, c, M[13], S12, 0xFD987193);
    FF(c, d, a, b, M[14], S13, 0xA679438E);
    FF(b, c, d, a, M[15], S14, 0x49B40821);

    // Ronda 2
    GG(a, b, c, d, M[1],  S21, 0xF61E2562);
    GG(d, a, b, c, M[6],  S22, 0xC040B340);
    GG(c, d, a, b, M[11], S23, 0x265E5A51);
    GG(b, c, d, a, M[0],  S24, 0xE9B6C7AA);
    GG(a, b, c, d, M[5],  S21, 0xD62F105D);
    GG(d, a, b, c, M[10], S22, 0x02441453);
    GG(c, d, a, b, M[15], S23, 0xD8A1E681);
    GG(b, c, d, a, M[4],  S24, 0xE7D3FBC8);
    GG(a, b, c, d, M[9],  S21, 0x21E1CDE6);
    GG(d, a, b, c, M[14], S22, 0xC33707D6);
    GG(c, d, a, b, M[3],  S23, 0xF4D50D87);
    GG(b, c, d, a, M[8],  S24, 0x455A14ED);
    GG(a, b, c, d, M[13], S21, 0xA9E3E905);
    GG(d, a, b, c, M[2],  S22, 0xFCEFA3F8);
    GG(c, d, a, b, M[7],  S23, 0x676F02D9);
    GG(b, c, d, a, M[12], S24, 0x8D2A4C8A);

    // Ronda 3
    HH(a, b, c, d, M[5],  S31, 0xFFFA3942);
    HH(d, a, b, c, M[8],  S32, 0x8771F681);
    HH(c, d, a, b, M[11], S33, 0x6D9D6122);
    HH(b, c, d, a, M[14], S34, 0xFDE5380C);
    HH(a, b, c, d, M[1],  S31, 0xA4BEEA44);
    HH(d, a, b, c, M[4],  S32, 0x4BDECFA9);
    HH(c, d, a, b, M[7],  S33, 0xF6BB4B60);
    HH(b, c, d, a, M[10], S34, 0xBEBFBC70);
    HH(a, b, c, d, M[13], S31, 0x289B7EC6);
    HH(d, a, b, c, M[0],  S32, 0xEAA127FA);
    HH(c, d, a, b, M[3],  S33, 0xD4EF3085);
    HH(b, c, d, a, M[6],  S34, 0x04881D05);
    HH(a, b, c, d, M[9],  S31, 0xD9D4D039);
    HH(d, a, b, c, M[12], S32, 0xE6DB99E5);
    HH(c, d, a, b, M[15], S33, 0x1FA27CF8);
    HH(b, c, d, a, M[2],  S34, 0xC4AC5665);

    // Ronda 4
    II(a, b, c, d, M[0],  S41, 0xF4292244);
    II(d, a, b, c, M[7],  S42, 0x432AFF97);
    II(c, d, a, b, M[14], S43, 0xAB9423A7);
    II(b, c, d, a, M[5],  S44, 0xFC93A039);
    II(a, b, c, d, M[12], S41, 0x655B59C3);
    II(d, a, b, c, M[3],  S42, 0x8F0CCC92);
    II(c, d, a, b, M[10], S43, 0xFFEFF47D);
    II(b, c, d, a, M[1],  S44, 0x85845DD1);
    II(a, b, c, d, M[8],  S41, 0x6FA87E4F);
    II(d, a, b, c, M[15], S42, 0xFE2CE6E0);
    II(c, d, a, b, M[6],  S43, 0xA3014314);
    II(b, c, d, a, M[13], S44, 0x4E0811A1);
    II(a, b, c, d, M[4],  S41, 0xF7537E82);
    II(d, a, b, c, M[11], S42, 0xBD3AF235);
    II(c, d, a, b, M[2],  S43, 0x2AD7D2BB);
    II(b, c, d, a, M[9],  S44, 0xEB86D391);

    state[0] += a;
    state[1] += b;
    state[2] += c;
    state[3] += d;
}

__device__ void md5_init(MD5Ctx* ctx) {
    ctx->state[0] = 0x67452301;
    ctx->state[1] = 0xEFCDAB89;
    ctx->state[2] = 0x98BADCFE;
    ctx->state[3] = 0x10325476;
    ctx->bitlen = 0;
    ctx->buflen = 0;
}

__device__ void md5_update(MD5Ctx* ctx, const unsigned char* data, int len) {
    for (int i = 0; i < len; ++i) {
        ctx->buffer[ctx->buflen++] = data[i];
        if (ctx->buflen == 64) {
            md5_transform(ctx->state, ctx->buffer);
            ctx->bitlen += 512ULL;
            ctx->buflen = 0;
        }
    }
}

__device__ void md5_final(MD5Ctx* ctx, unsigned char digest[MD5_DIGEST_LENGTH]) {
    uint64 total_bits = ctx->bitlen + (uint64)ctx->buflen * 8ULL;

    ctx->buffer[ctx->buflen++] = 0x80;
    if (ctx->buflen > 56) {
        while (ctx->buflen < 64) {
            ctx->buffer[ctx->buflen++] = 0x00;
        }
        md5_transform(ctx->state, ctx->buffer);
        ctx->buflen = 0;
    }
    while (ctx->buflen < 56) {
        ctx->buffer[ctx->buflen++] = 0x00;
    }

    uint32_to_bytes((uint32)(total_bits & 0xFFFFFFFFULL), &ctx->buffer[56]);
    uint32_to_bytes((uint32)(total_bits >> 32), &ctx->buffer[60]);
    md5_transform(ctx->state, ctx->buffer);

    uint32_to_bytes(ctx->state[0], &digest[0]);
    uint32_to_bytes(ctx->state[1], &digest[4]);
    uint32_to_bytes(ctx->state[2], &digest[8]);
    uint32_to_bytes(ctx->state[3], &digest[12]);
}

__device__ void ulong_to_str(unsigned long long n, char* str, int& len) {
    len = 0;
    if (n == 0) {
        str[len++] = '0';
        str[len] = '\0';
        return;
    }
    char tmp[MAX_ULL_STR];
    int i = 0;
    while (n > 0 && i < MAX_ULL_STR - 1) {
        tmp[i++] = char('0' + (n % 10));
        n /= 10;
    }
    while (i > 0 && len < MAX_ULL_STR - 1) {
        str[len++] = tmp[--i];
    }
    str[len] = '\0';
}

struct GpuResult {
    unsigned long long found_nonce;
    unsigned char      block_hash[MD5_DIGEST_LENGTH];
    int                solution_found;
};

__global__ void mineKernel(
    const char* prefix,          int prefix_len,
    const char* suffix,          int suffix_len,
    unsigned long long           start_nonce,
    unsigned long long           range_span,
    const unsigned char*         target_nibbles,
    int                          target_nibble_len,
    GpuResult*                   res_d
) {
    unsigned long long tid = (unsigned long long)blockIdx.x * blockDim.x + threadIdx.x;
    unsigned long long stride = (unsigned long long)gridDim.x * blockDim.x;

    // Precomputar estado MD5 del prefijo (compartido para todos los nonces de este hilo)
    MD5Ctx prefix_ctx;
    md5_init(&prefix_ctx);
    md5_update(&prefix_ctx, reinterpret_cast<const unsigned char*>(prefix), prefix_len);

    for (unsigned long long offset = tid; ; offset += stride) {
        if (offset > range_span) break;
        if (atomicAdd(&res_d->solution_found, 0) > 0) break;

        unsigned long long nonce = start_nonce + offset;

        char nstr[MAX_ULL_STR];
        int nlen = 0;
        ulong_to_str(nonce, nstr, nlen);

        MD5Ctx ctx = prefix_ctx;
        md5_update(&ctx, reinterpret_cast<const unsigned char*>(nstr), nlen);
        md5_update(&ctx, reinterpret_cast<const unsigned char*>(suffix), suffix_len);

        unsigned char hash[MD5_DIGEST_LENGTH];
        md5_final(&ctx, hash);

        bool ok = true;
        for (int i = 0; i < target_nibble_len; ++i) {
            unsigned char byte_val = hash[i / 2];
            unsigned char nibble = (i % 2 == 0) ? ((byte_val >> 4) & 0x0F) : (byte_val & 0x0F);
            if (nibble != target_nibbles[i]) {
                ok = false;
                break;
            }
        }

        if (ok) {
            unsigned long long prev = atomicCAS(&res_d->found_nonce, ULLONG_MAX, nonce);
            if (prev == ULLONG_MAX) {
                for (int i = 0; i < MD5_DIGEST_LENGTH; ++i) {
                    res_d->block_hash[i] = hash[i];
                }
                __threadfence();
                atomicExch(&res_d->solution_found, 1);
            }
            break;
        }

        if (range_span - offset < stride) break;
    }
}

void log_host(const std::string& msg) {
    std::cerr << "[LOG] " << msg << std::endl;
}

unsigned long long parse_ull(const char* s, const std::string& name) {
    std::string str(s);
    if (str == "-1") {
        return ULLONG_MAX;
    }
    try {
        size_t idx = 0;
        unsigned long long val = std::stoull(str, &idx, 10);
        if (idx != str.size()) {
            throw std::invalid_argument("Caracteres inválidos");
        }
        return val;
    } catch (const std::exception& e) {
        log_host("Error parseando " + name + " ('" + str + "'): " + e.what());
        std::exit(1);
    }
}

json load_json(const std::string& path) {
    std::ifstream in(path);
    if (!in) {
        log_host("Error: No se pudo abrir el archivo JSON: " + path);
        std::exit(1);
    }
    std::stringstream ss;
    ss << in.rdbuf();
    try {
        return json::parse(ss.str());
    } catch (const json::parse_error& e) {
        log_host("Error de parseo JSON en '" + path + "': " + std::string(e.what()));
        std::exit(1);
    }
}

std::string extract_diff(const json& j) {
    if (j.count("dificultad") && j["dificultad"].is_string()) {
        return j["dificultad"].get<std::string>();
    }
    if (j.count("configuracion") && j["configuracion"].count("dificultad") && j["configuracion"]["dificultad"].is_string()) {
        return j["configuracion"]["dificultad"].get<std::string>();
    }
    log_host("Error: Campo 'dificultad' no encontrado o inválido en el JSON.");
    std::exit(1);
}

int hex2nibbles(const std::string& hex, unsigned char* out) {
    if (hex.empty() || hex.length() > MAX_TARGET_NIBBLES) {
        log_host("Error: Longitud de dificultad hex inválida.");
        std::exit(1);
    }
    for (size_t i = 0; i < hex.length(); ++i) {
        char c = hex[i];
        if (c >= '0' && c <= '9') out[i] = static_cast<unsigned char>(c - '0');
        else if (c >= 'a' && c <= 'f') out[i] = static_cast<unsigned char>(c - 'a' + 10);
        else if (c >= 'A' && c <= 'F') out[i] = static_cast<unsigned char>(c - 'A' + 10);
        else {
            log_host("Error: Carácter hexadecimal inválido en dificultad: " + std::string(1, c));
            std::exit(1);
        }
    }
    return static_cast<int>(hex.length());
}

int main(int argc, char** argv) {
    std::cerr.sync_with_stdio(true);
    std::cerr << std::unitbuf;

    if (argc != 4) {
        log_host("Uso: MineroMD5 <json_file> <start_nonce> <end_nonce>");
        return 1;
    }

    int dev = 0;
    cudaDeviceProp prop{};

    try {
        log_host("Inicializando ejecución CUDA...");
        CUDA_CHECK(cudaGetDevice(&dev));
        CUDA_CHECK(cudaGetDeviceProperties(&prop, dev));
        log_host(std::string("GPU: ") + prop.name);

        json jb = load_json(argv[1]);
        std::string diff = extract_diff(jb);
        log_host("Dificultad: " + diff);

        unsigned char target_nibbles[MAX_TARGET_NIBBLES];
        int tlen = hex2nibbles(diff, target_nibbles);

        // Conservar todos los campos del bloque (solo quitar 'hash' y fijar 'nonce': 0)
        jb.erase("hash");
        jb["nonce"] = 0;

        std::string compact_json_with_placeholder = jb.dump(-1, ' ', false, nlohmann::json::error_handler_t::strict);
        std::string nonce_placeholder = "\"nonce\":0";
        size_t nonce_pos_start = compact_json_with_placeholder.find(nonce_placeholder);

        if (nonce_pos_start == std::string::npos) {
            log_host("Error interno: No se encontró el marcador de nonce en el JSON.");
            return 1;
        }

        std::string prefix_str = compact_json_with_placeholder.substr(0, nonce_pos_start + std::string("\"nonce\":").length());
        std::string suffix_str = compact_json_with_placeholder.substr(nonce_pos_start + nonce_placeholder.length());

        auto start_nonce = parse_ull(argv[2], "start_nonce");
        auto end_nonce   = parse_ull(argv[3], "end_nonce");
        if (start_nonce > end_nonce) {
            log_host("Error: Rango inválido. 'start_nonce' debe ser menor o igual a 'end_nonce'.");
            return 1;
        }

        unsigned long long range_span = end_nonce - start_nonce;

        char          *d_pre = nullptr, *d_suf = nullptr;
        unsigned char *d_tar = nullptr;
        GpuResult     *d_res = nullptr;

        CUDA_CHECK(cudaMalloc(&d_pre, prefix_str.size() + 1));
        CUDA_CHECK(cudaMalloc(&d_suf, suffix_str.size() + 1));
        CUDA_CHECK(cudaMalloc(&d_tar, tlen));
        CUDA_CHECK(cudaMalloc(&d_res, sizeof(GpuResult)));

        CUDA_CHECK(cudaMemcpy(d_pre, prefix_str.c_str(), prefix_str.size() + 1, cudaMemcpyHostToDevice));
        CUDA_CHECK(cudaMemcpy(d_suf, suffix_str.c_str(), suffix_str.size() + 1, cudaMemcpyHostToDevice));
        CUDA_CHECK(cudaMemcpy(d_tar, target_nibbles, tlen, cudaMemcpyHostToDevice));

        GpuResult init_res{ ULLONG_MAX, {0}, 0 };
        CUDA_CHECK(cudaMemcpy(d_res, &init_res, sizeof(init_res), cudaMemcpyHostToDevice));

        const int threads_per_block = 256;
        // Limitar bloques para aprovechar SMs con grid-stride loop sin overflow de 32 bits
        const unsigned long long max_grid_blocks = std::min<unsigned long long>(
            static_cast<unsigned long long>(prop.maxGridSize[0]),
            65535ULL
        );
        unsigned long long needed_blocks = (range_span / threads_per_block) + 1ULL;
        int num_blocks = static_cast<int>(std::min(needed_blocks, max_grid_blocks));

        log_host("Lanzando kernel con " + std::to_string(num_blocks) + " bloques de " + std::to_string(threads_per_block) + " hilos.");

        auto t0 = std::chrono::high_resolution_clock::now();
        mineKernel<<<num_blocks, threads_per_block>>>(
            d_pre, (int)prefix_str.size(),
            d_suf, (int)suffix_str.size(),
            start_nonce, range_span,
            d_tar, tlen,
            d_res
        );
        CUDA_CHECK(cudaGetLastError());
        CUDA_CHECK(cudaDeviceSynchronize());
        auto t1 = std::chrono::high_resolution_clock::now();

        GpuResult final_output{};
        CUDA_CHECK(cudaMemcpy(&final_output, d_res, sizeof(final_output), cudaMemcpyDeviceToHost));

        cudaFree(d_pre);
        cudaFree(d_suf);
        cudaFree(d_tar);
        cudaFree(d_res);

        double elapsed_ms = std::chrono::duration<double, std::milli>(t1 - t0).count();
        json result_json_output;
        result_json_output["elapsed_time_ms"] = int64_t(elapsed_ms);

        if (final_output.solution_found) {
            char hash_str[33];
            for (int i = 0; i < MD5_DIGEST_LENGTH; ++i) {
                std::snprintf(hash_str + 2 * i, 3, "%02x", final_output.block_hash[i]);
            }
            hash_str[32] = '\0';

            result_json_output["status"]            = "solution_found";
            result_json_output["nonce_found"]       = final_output.found_nonce;
            result_json_output["block_hash_result"] = std::string(hash_str);
            log_host("¡SOLUCIÓN ENCONTRADA! Nonce: " + std::to_string(final_output.found_nonce) + ", Hash: " + std::string(hash_str));
        } else {
            result_json_output["status"] = "no_solution_found";
            result_json_output["reason"] = "No se encontró un nonce válido en el rango especificado.";
            log_host("No se encontró solución en el rango especificado.");
        }

        std::cout << result_json_output.dump() << std::endl;
        return 0;

    } catch (const std::exception& e) {
        log_host(std::string("Error fatal inesperado: ") + e.what());
        return 1;
    }
}
