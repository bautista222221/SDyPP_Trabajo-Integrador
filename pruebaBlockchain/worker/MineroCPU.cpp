#include <algorithm>
#include <chrono>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>
#include <openssl/evp.h>
#include "json.hpp"

using json = nlohmann::json;

#define MD5_DIGEST_LEN 16

void log(const std::string& msg) {
    std::cerr << "[LOG] " << msg << std::endl;
}

unsigned long long parse_nonce(const char* str, const std::string& name) {
    std::string s(str);
    if (s == "-1") {
        return ULLONG_MAX;
    }
    try {
        size_t idx = 0;
        unsigned long long val = std::stoull(s, &idx, 10);
        if (idx != s.size()) {
            throw std::invalid_argument("Caracteres extraños en el número");
        }
        return val;
    } catch (const std::exception& e) {
        log("Error al convertir " + name + " ('" + s + "'): " + e.what());
        throw;
    }
}

int hexCharToInt(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

bool parse_hex_nibbles(const std::string& hex_string, std::vector<unsigned char>& nibbles) {
    if (hex_string.empty() || hex_string.size() > 32) {
        return false;
    }
    nibbles.clear();
    nibbles.reserve(hex_string.size());
    for (char c : hex_string) {
        int val = hexCharToInt(c);
        if (val < 0) return false;
        nibbles.push_back(static_cast<unsigned char>(val));
    }
    return true;
}

bool md5_matches_nibbles(
    EVP_MD_CTX* ctx,
    const std::string& data,
    const std::vector<unsigned char>& target_nibbles,
    unsigned char* result_hash
) {
    unsigned int out_len = 0;
    if (EVP_DigestInit_ex(ctx, EVP_md5(), nullptr) != 1 ||
        EVP_DigestUpdate(ctx, data.data(), data.size()) != 1 ||
        EVP_DigestFinal_ex(ctx, result_hash, &out_len) != 1) {
        throw std::runtime_error("Error al calcular MD5 con OpenSSL EVP");
    }

    for (size_t i = 0; i < target_nibbles.size(); ++i) {
        unsigned char byte_val = result_hash[i / 2];
        unsigned char nibble = (i % 2 == 0) ? ((byte_val >> 4) & 0x0F) : (byte_val & 0x0F);
        if (nibble != target_nibbles[i]) {
            return false;
        }
    }
    return true;
}

json cargar_bloque_json(const std::string& path) {
    std::ifstream file(path);
    if (!file) {
        log("No se pudo abrir el archivo JSON: " + path);
        throw std::runtime_error("Archivo no accesible");
    }
    std::stringstream ss;
    ss << file.rdbuf();
    return json::parse(ss.str());
}

json minar(
    json bloque_json,
    unsigned long long start_nonce,
    unsigned long long end_nonce,
    const std::vector<unsigned char>& target_nibbles
) {
    unsigned char final_hash[MD5_DIGEST_LEN];
    unsigned long long nonce_encontrado = 0;
    bool encontrado = false;

    // Eliminar "hash" si viniera en el JSON y preparar placeholder de nonce
    bloque_json.erase("hash");
    bloque_json["nonce"] = 0;

    std::string compact = bloque_json.dump(-1, ' ', false, nlohmann::json::error_handler_t::strict);
    const std::string marker = "\"nonce\":0";
    size_t pos = compact.find(marker);
    if (pos == std::string::npos) {
        throw std::runtime_error("No se encontró el marcador '\"nonce\":0' en el JSON serializado");
    }

    std::string prefix = compact.substr(0, pos + std::string("\"nonce\":").size());
    std::string suffix = compact.substr(pos + marker.size());

    EVP_MD_CTX* ctx = EVP_MD_CTX_new();
    if (!ctx) {
        throw std::runtime_error("No se pudo crear EVP_MD_CTX");
    }

    std::string buffer;
    buffer.reserve(prefix.size() + 24 + suffix.size());

    auto t0 = std::chrono::high_resolution_clock::now();

    try {
        for (unsigned long long nonce = start_nonce; ; ++nonce) {
            buffer.clear();
            buffer.append(prefix);
            buffer.append(std::to_string(nonce));
            buffer.append(suffix);

            if (nonce == start_nonce || nonce == start_nonce + 1) {
                log("Bloque serializado (nonce " + std::to_string(nonce) + "): " + buffer);
            }

            if (md5_matches_nibbles(ctx, buffer, target_nibbles, final_hash)) {
                encontrado = true;
                nonce_encontrado = nonce;
                break;
            }

            if (nonce == end_nonce) {
                break;
            }
        }
    } catch (...) {
        EVP_MD_CTX_free(ctx);
        throw;
    }

    EVP_MD_CTX_free(ctx);

    auto t1 = std::chrono::high_resolution_clock::now();
    auto ms = std::chrono::duration<double, std::milli>(t1 - t0).count();

    json resultado;
    resultado["elapsed_time_ms"] = static_cast<int64_t>(ms);

    if (encontrado) {
        char hash_str[33];
        for (int i = 0; i < MD5_DIGEST_LEN; ++i) {
            std::snprintf(&hash_str[i * 2], 3, "%02x", final_hash[i]);
        }
        hash_str[32] = '\0';

        resultado["status"] = "solution_found";
        resultado["nonce_found"] = nonce_encontrado;
        resultado["block_hash_result"] = std::string(hash_str);
    } else {
        resultado["status"] = "no_solution_found";
        resultado["reason"] = "No se encontró un nonce válido.";
    }

    return resultado;
}

int main(int argc, char* argv[]) {
    if (argc != 4) {
        log("Uso: <ejecutable> <archivo_json> <start_nonce> <end_nonce>");
        return 1;
    }
    std::cerr.sync_with_stdio(true);
    std::cerr << std::unitbuf;

    try {
        log("Inicializando ejecución...");
        std::string archivo_json = argv[1];
        unsigned long long start_nonce = parse_nonce(argv[2], "start_nonce");
        unsigned long long end_nonce   = parse_nonce(argv[3], "end_nonce");

        if (start_nonce > end_nonce) {
            log("Error: Rango de nonce inválido.");
            return 1;
        }

        log("Cargando JSON...");
        json bloque_json = cargar_bloque_json(archivo_json);

        log("Extrayendo dificultad...");
        std::string dificultad_hex;
        if (bloque_json.contains("dificultad") && bloque_json["dificultad"].is_string()) {
            dificultad_hex = bloque_json["dificultad"];
        } else if (bloque_json.contains("configuracion") &&
                   bloque_json["configuracion"].contains("dificultad") &&
                   bloque_json["configuracion"]["dificultad"].is_string()) {
            dificultad_hex = bloque_json["configuracion"]["dificultad"];
        } else {
            log("Bloque JSON inválido: falta campo 'dificultad'");
            return 1;
        }
        log("Dificultad hex: " + dificultad_hex);

        std::vector<unsigned char> target_nibbles;
        if (!parse_hex_nibbles(dificultad_hex, target_nibbles)) {
            log("Prefijo de dificultad inválido.");
            return 1;
        }

        log("Iniciando búsqueda de nonce...");
        json resultado = minar(bloque_json, start_nonce, end_nonce, target_nibbles);

        std::cout << resultado.dump() << std::endl;
        return 0;

    } catch (const std::exception& e) {
        log(std::string("Error fatal: ") + e.what());
        return 1;
    }
}
