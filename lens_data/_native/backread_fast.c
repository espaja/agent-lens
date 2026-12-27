/*
 * backread_fast.c — Zero-dependency read-only C11 acceleration kernels for Backread.
 *
 * Build flags:
 *   macOS: clang -O3 -std=c11 -dynamiclib -fPIC -Wall -Wextra -lpthread backread_fast.c -o libbackread_fast_<sha>.dylib
 *   Linux: cc -O3 -std=c11 -shared -fPIC -Wall -Wextra backread_fast.c -o libbackread_fast_<sha>.so -lpthread
 *
 * Design invariants:
 * - Zero Python.h, zero libsqlite3, zero external dependencies (pure C11 + POSIX + pthreads).
 * - Every file and directory is opened strictly O_RDONLY (read-only).
 * - Never replaces secret redaction (Python schema.scrub_sensitive_text owns all redaction).
 * - Python owns all SQLite writes and transactions.
 * - Strict RFC 8259 JSON token scanner (zero regexes) with ARM64 NEON fast string skipping.
 * - On any error, returns non-zero so Python seamlessly falls back to pure Python.
 *
 * Mirrored Python parsers (keep in sync or mark fallback:true on format changes):
 * - br_scan_usage_files:
 *     lens_data/usage_stats.py:_parse_codex_chunk, _parse_claude_chunk,
 *     _parse_antigravity_chunk, _parse_pi_chunk, _parse_ts_ms, _bound_turn_ms
 * - br_scan_transcripts_lite:
 *     lens_data/session_store.py:parse_transcript_file(lite_telemetry=True),
 *     _parse_transcript_lite_events, _load_full_tool_calls_by_step,
 *     _serialize_transcript_tel, unquote_arg, _extract_user_request_full,
 *     _extract_mcp_server_from_tool
 * - br_extract_messages_batch:
 *     lens_data/session_archive.py:read_messages (line pre-filter, JSON decode,
 *     message_text, pending_final/compacted sentinel, posts/fallback extraction)
 * - br_scandir_stat_batch / br_stat_verify_batch / backread_verify_stat_sigs_bin:
 *     lens_data/parse_cache.py:file_stat_sig, lens_data/usage_stats.py:_scandir_jsonl,
 *     lens_data/session_archive.py:_scandir_files, lens_data/session_store.py:_fast_paths_sig,
 *     lens_data/recent_work.py:_verify_watch_paths
 * - br_scan_external_heads_batch:
 *     lens_data/external_sessions.py:_inspect_claude_jsonl_head, _inspect_pi_jsonl_head
 * - br_filter_activity_tails_batch:
 *     lens_data/activity.py:_parse_tail_file_checked, Trace.feed
 */

#if defined(__APPLE__)
#define _DARWIN_C_SOURCE 1
#else
#define _GNU_SOURCE 1
#endif

#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <math.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#if defined(__APPLE__)
#include <dispatch/dispatch.h>
#include <sys/attr.h>
#include <sys/vnode.h>
#endif

#if defined(__aarch64__)
#include <arm_neon.h>
#endif

#define BR_ABI_VERSION 1
#define BR_EXPORT __attribute__((visibility("default")))

#if defined(__APPLE__)
#define BR_STAT_MTIME_NS(st) ((int64_t)(st).st_mtimespec.tv_sec * 1000000000LL + (int64_t)(st).st_mtimespec.tv_nsec)
#define BR_STAT_MTIME_SEC_D(st) ((double)(st).st_mtimespec.tv_sec + (double)(st).st_mtimespec.tv_nsec * 1e-9)
#else
#define BR_STAT_MTIME_NS(st) ((int64_t)(st).st_mtim.tv_sec * 1000000000LL + (int64_t)(st).st_mtim.tv_nsec)
#define BR_STAT_MTIME_SEC_D(st) ((double)(st).st_mtim.tv_sec + (double)(st).st_mtim.tv_nsec * 1e-9)
#endif

#define BR_CHUNK_THRESHOLD (4ULL * 1024ULL * 1024ULL)
#define BR_CHUNK_SIZE      (8ULL * 1024ULL * 1024ULL)
#define BR_JSON_MAX_DEPTH  256

/* =========================================================================
 * Exported ABI / Memory Helpers
 * ========================================================================= */

BR_EXPORT int br_abi_version(void) {
    return BR_ABI_VERSION;
}

BR_EXPORT void br_free(void *ptr) {
    free(ptr);
}

/* =========================================================================
 * Growable Byte Buffer (Buf)
 * ========================================================================= */

typedef struct {
    char  *data;
    size_t len;
    size_t cap;
    int    oom;
} Buf;

static void buf_init(Buf *b) {
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
    b->oom = 0;
}

static void buf_free(Buf *b) {
    free(b->data);
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
    b->oom = 0;
}

static void buf_clear(Buf *b) {
    b->len = 0;
    if (b->data && b->cap > 0) b->data[0] = '\0';
}

static int buf_reserve(Buf *b, size_t extra) {
    if (b->oom) return 0;
    if (extra > SIZE_MAX - b->len - 1) {
        b->oom = 1;
        return 0;
    }
    size_t need = b->len + extra + 1;
    if (need <= b->cap) return 1;
    size_t ncap = b->cap ? b->cap : 256;
    while (ncap < need) {
        if (ncap > SIZE_MAX / 2) {
            ncap = need;
            break;
        }
        ncap *= 2;
    }
    char *nd = (char *)realloc(b->data, ncap);
    if (!nd) {
        b->oom = 1;
        return 0;
    }
    b->data = nd;
    b->cap = ncap;
    return 1;
}

static inline void buf_push(Buf *b, char c) {
    if (b->len + 2 > b->cap) {
        if (!buf_reserve(b, 64)) return;
    }
    b->data[b->len++] = c;
    b->data[b->len] = '\0';
}

static inline void buf_append(Buf *b, const char *s, size_t n) {
    if (n == 0) return;
    if (!buf_reserve(b, n)) return;
    memcpy(b->data + b->len, s, n);
    b->len += n;
    b->data[b->len] = '\0';
}

static inline void buf_append_cstr(Buf *b, const char *s) {
    if (!s) return;
    buf_append(b, s, strlen(s));
}

static void buf_append_i64(Buf *b, int64_t v) {
    char tmp[32];
    int n = snprintf(tmp, sizeof(tmp), "%lld", (long long)v);
    if (n > 0) buf_append(b, tmp, (size_t)n);
}

static void buf_append_u64(Buf *b, uint64_t v) {
    char tmp[32];
    int n = snprintf(tmp, sizeof(tmp), "%llu", (unsigned long long)v);
    if (n > 0) buf_append(b, tmp, (size_t)n);
}

static void buf_append_double(Buf *b, double v) {
    if (!isfinite(v)) {
        buf_append(b, "null", 4);
        return;
    }
    char tmp[64];
    int n = snprintf(tmp, sizeof(tmp), "%.17g", v);
    if (n > 0) buf_append(b, tmp, (size_t)n);
}

/* Emit JSON-escaped string. Handles WTF-8 encoded lone surrogates (0xED 0xA0..0xBF 0x80..0xBF)
 * cleanly by re-emitting \uXXXX so Python json.loads reconstructs exact str. */
static void buf_append_json_str(Buf *b, const char *s, size_t n) {
    static const char hex[] = "0123456789abcdef";
    buf_push(b, '"');
    if (!s || n == 0) {
        buf_push(b, '"');
        return;
    }
    if (!buf_reserve(b, n + 16)) return;
    size_t i = 0;
    while (i < n) {
        unsigned char c = (unsigned char)s[i];
        if (c == '"') {
            buf_append(b, "\\\"", 2);
            i++;
        } else if (c == '\\') {
            buf_append(b, "\\\\", 2);
            i++;
        } else if (c == '\b') {
            buf_append(b, "\\b", 2);
            i++;
        } else if (c == '\f') {
            buf_append(b, "\\f", 2);
            i++;
        } else if (c == '\n') {
            buf_append(b, "\\n", 2);
            i++;
        } else if (c == '\r') {
            buf_append(b, "\\r", 2);
            i++;
        } else if (c == '\t') {
            buf_append(b, "\\t", 2);
            i++;
        } else if (c < 0x20) {
            char esc[6] = {'\\', 'u', '0', '0', hex[(c >> 4) & 0xF], hex[c & 0xF]};
            buf_append(b, esc, 6);
            i++;
        } else if (c == 0xED && i + 2 < n &&
                   ((unsigned char)s[i + 1] >= 0xA0 && (unsigned char)s[i + 1] <= 0xBF) &&
                   ((unsigned char)s[i + 2] >= 0x80 && (unsigned char)s[i + 2] <= 0xBF)) {
            /* WTF-8 lone surrogate U+D800..U+DFFF -> emit \uXXXX */
            uint32_t cp = ((uint32_t)(c & 0x0F) << 12) |
                          ((uint32_t)((unsigned char)s[i + 1] & 0x3F) << 6) |
                          ((uint32_t)((unsigned char)s[i + 2] & 0x3F));
            char esc[6] = {
                '\\', 'u',
                hex[(cp >> 12) & 0xF], hex[(cp >> 8) & 0xF],
                hex[(cp >> 4) & 0xF], hex[cp & 0xF]
            };
            buf_append(b, esc, 6);
            i += 3;
        } else {
            /* Fast run copy of safe ASCII / UTF-8 bytes */
            size_t start = i;
            i++;
            while (i < n) {
                unsigned char nc = (unsigned char)s[i];
                if (nc < 0x20 || nc == '"' || nc == '\\' || nc == 0xED) break;
                i++;
            }
            buf_append(b, s + start, i - start);
        }
    }
    buf_push(b, '"');
}

static void buf_append_json_cstr(Buf *b, const char *s) {
    buf_append_json_str(b, s ? s : "", s ? strlen(s) : 0);
}

static char *br_strndup_safe(const char *s, size_t n) {
    char *r = (char *)malloc(n + 1);
    if (!r) return NULL;
    if (n > 0) memcpy(r, s, n);
    r[n] = '\0';
    return r;
}

static char *br_strdup_safe(const char *s) {
    if (!s) return br_strndup_safe("", 0);
    return br_strndup_safe(s, strlen(s));
}

/* =========================================================================
 * UTF-8 Validation & Codepoint Encoding (WTF-8 for lone surrogates)
 * ========================================================================= */

typedef enum {
    JS_UTF8_IGNORE  = 0, /* matches Python bytes.decode("utf-8", errors="ignore") */
    JS_UTF8_REPLACE = 1, /* matches Python bytes.decode("utf-8", errors="replace") */
    JS_UTF8_STRICT  = 2  /* matches Python json.loads(bytes) strict UTF-8 */
} JsUtf8Mode;

/* Decode one UTF-8 sequence at s[0..rem-1]. Returns byte length (1..4) if valid, 0 if invalid. */
static inline size_t utf8_valid_seq(const unsigned char *s, size_t rem) {
    unsigned char c0 = s[0];
    if (c0 < 0x80) return 1;
    if (c0 >= 0xC2 && c0 <= 0xDF) {
        if (rem >= 2 && (s[1] & 0xC0) == 0x80) return 2;
        return 0;
    }
    if (c0 == 0xE0) {
        if (rem >= 3 && s[1] >= 0xA0 && s[1] <= 0xBF && (s[2] & 0xC0) == 0x80) return 3;
        return 0;
    }
    if ((c0 >= 0xE1 && c0 <= 0xEC) || (c0 >= 0xEE && c0 <= 0xEF)) {
        if (rem >= 3 && (s[1] & 0xC0) == 0x80 && (s[2] & 0xC0) == 0x80) return 3;
        return 0;
    }
    if (c0 == 0xED) {
        if (rem >= 3 && s[1] >= 0x80 && s[1] <= 0x9F && (s[2] & 0xC0) == 0x80) return 3;
        return 0;
    }
    if (c0 == 0xF0) {
        if (rem >= 4 && s[1] >= 0x90 && s[1] <= 0xBF && (s[2] & 0xC0) == 0x80 && (s[3] & 0xC0) == 0x80) return 4;
        return 0;
    }
    if (c0 >= 0xF1 && c0 <= 0xF3) {
        if (rem >= 4 && (s[1] & 0xC0) == 0x80 && (s[2] & 0xC0) == 0x80 && (s[3] & 0xC0) == 0x80) return 4;
        return 0;
    }
    if (c0 == 0xF4) {
        if (rem >= 4 && s[1] >= 0x80 && s[1] <= 0x8F && (s[2] & 0xC0) == 0x80 && (s[3] & 0xC0) == 0x80) return 4;
        return 0;
    }
    return 0;
}

static int utf8_is_valid_buf(const char *s, size_t n) {
    const unsigned char *p = (const unsigned char *)s;
    size_t i = 0;
    while (i < n) {
        if (p[i] < 0x80) {
            i++;
            continue;
        }
        size_t adv = utf8_valid_seq(p + i, n - i);
        if (adv == 0) return 0;
        i += adv;
    }
    return 1;
}

/* Count Python-compatible UTF-8 decoded characters (matching errors="replace" len(ln)). */
static size_t utf8_char_len_replace(const char *s, size_t n) {
    const unsigned char *p = (const unsigned char *)s;
    size_t i = 0, chars = 0;
    while (i < n) {
        if (p[i] < 0x80) {
            i++;
            chars++;
            continue;
        }
        size_t adv = utf8_valid_seq(p + i, n - i);
        if (adv > 0) {
            i += adv;
        } else {
            i++;
        }
        chars++;
    }
    return chars;
}

static void buf_append_utf8_cp(Buf *b, uint32_t cp) {
    char tmp[4];
    if (cp < 0x80) {
        tmp[0] = (char)cp;
        buf_append(b, tmp, 1);
    } else if (cp < 0x800) {
        tmp[0] = (char)(0xC0 | (cp >> 6));
        tmp[1] = (char)(0x80 | (cp & 0x3F));
        buf_append(b, tmp, 2);
    } else if (cp < 0x10000) {
        tmp[0] = (char)(0xE0 | (cp >> 12));
        tmp[1] = (char)(0x80 | ((cp >> 6) & 0x3F));
        tmp[2] = (char)(0x80 | (cp & 0x3F));
        buf_append(b, tmp, 3);
    } else if (cp <= 0x10FFFF) {
        tmp[0] = (char)(0xF0 | (cp >> 18));
        tmp[1] = (char)(0x80 | ((cp >> 12) & 0x3F));
        tmp[2] = (char)(0x80 | ((cp >> 6) & 0x3F));
        tmp[3] = (char)(0x80 | (cp & 0x3F));
        buf_append(b, tmp, 4);
    }
}

/* =========================================================================
 * Strict RFC 8259 Zero-Copy Streaming JSON Parser (ARM64 NEON fast skip)
 * ========================================================================= */

static inline int hex_val(unsigned char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static inline const char *js_skip_ws(const char *p, const char *end) {
    while (p < end && (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r')) p++;
    return p;
}

/* Strictly validates and skips a JSON string starting at *p == '"'.
 * Uses ARM64 NEON 16-byte SIMD scan on Apple Silicon for >50 GB/s skipping. */
static const char *js_skip_string(const char *p, const char *end) {
    if (p >= end || *p != '"') return NULL;
    p++;
#if defined(__aarch64__)
    const uint8x16_t v_quote  = vdupq_n_u8('"');
    const uint8x16_t v_bslash = vdupq_n_u8('\\');
    const uint8x16_t v_ctrl   = vdupq_n_u8(0x20);
#endif
    while (p < end) {
#if defined(__aarch64__)
        while (p + 16 <= end) {
            uint8x16_t v = vld1q_u8((const uint8_t *)p);
            uint8x16_t m = vorrq_u8(vorrq_u8(vceqq_u8(v, v_quote), vceqq_u8(v, v_bslash)), vcltq_u8(v, v_ctrl));
            if (vmaxvq_u8(m) == 0) {
                p += 16;
                continue;
            }
            break;
        }
#endif
        if (p >= end) return NULL;
        unsigned char c = (unsigned char)*p;
        if (c == '"') return p + 1;
        if (c == '\\') {
            p++;
            if (p >= end) return NULL;
            unsigned char e = (unsigned char)*p;
            switch (e) {
                case '"': case '\\': case '/': case 'b': case 'f': case 'n': case 'r': case 't':
                    p++;
                    break;
                case 'u':
                    if (p + 4 >= end) return NULL;
                    if (hex_val((unsigned char)p[1]) < 0 || hex_val((unsigned char)p[2]) < 0 ||
                        hex_val((unsigned char)p[3]) < 0 || hex_val((unsigned char)p[4]) < 0)
                        return NULL;
                    p += 5;
                    break;
                default:
                    return NULL;
            }
        } else if (c < 0x20) {
            return NULL;
        } else {
            p++;
        }
    }
    return NULL;
}

/* Parse JSON string starting at *p == '"' into out (appending or replacing via buf_clear before call).
 * Returns pointer after closing '"' or NULL on invalid syntax / strict UTF-8 error. */
static const char *js_parse_string(const char *p, const char *end, Buf *out, JsUtf8Mode mode) {
    if (p >= end || *p != '"') return NULL;
    p++;
    while (p < end) {
        const char *run_start = p;
        while (p < end) {
            unsigned char c = (unsigned char)*p;
            if (c == '"' || c == '\\' || c < 0x20 || c >= 0x80) break;
            p++;
        }
        if (p > run_start) {
            buf_append(out, run_start, (size_t)(p - run_start));
        }
        if (p >= end) return NULL;
        unsigned char c = (unsigned char)*p;
        if (c == '"') return p + 1;
        if (c < 0x20) return NULL;
        if (c >= 0x80) {
            size_t adv = utf8_valid_seq((const unsigned char *)p, (size_t)(end - p));
            if (adv > 0) {
                buf_append(out, p, adv);
                p += adv;
            } else {
                if (mode == JS_UTF8_STRICT) return NULL;
                if (mode == JS_UTF8_REPLACE) {
                    buf_append(out, "\xEF\xBF\xBD", 3);
                }
                p++;
            }
            continue;
        }
        /* Escape sequence */
        p++;
        if (p >= end) return NULL;
        unsigned char e = (unsigned char)*p;
        switch (e) {
            case '"':  buf_push(out, '"');  p++; break;
            case '\\': buf_push(out, '\\'); p++; break;
            case '/':  buf_push(out, '/');  p++; break;
            case 'b':  buf_push(out, '\b'); p++; break;
            case 'f':  buf_push(out, '\f'); p++; break;
            case 'n':  buf_push(out, '\n'); p++; break;
            case 'r':  buf_push(out, '\r'); p++; break;
            case 't':  buf_push(out, '\t'); p++; break;
            case 'u': {
                if (p + 4 >= end) return NULL;
                int h1 = hex_val((unsigned char)p[1]);
                int h2 = hex_val((unsigned char)p[2]);
                int h3 = hex_val((unsigned char)p[3]);
                int h4 = hex_val((unsigned char)p[4]);
                if (h1 < 0 || h2 < 0 || h3 < 0 || h4 < 0) return NULL;
                uint32_t u1 = (uint32_t)((h1 << 12) | (h2 << 8) | (h3 << 4) | h4);
                p += 5;
                if (u1 >= 0xD800 && u1 <= 0xDBFF) {
                    /* High surrogate — check for following low surrogate \uDC00..\uDFFF */
                    if (p + 6 <= end && p[0] == '\\' && p[1] == 'u') {
                        int l1 = hex_val((unsigned char)p[2]);
                        int l2 = hex_val((unsigned char)p[3]);
                        int l3 = hex_val((unsigned char)p[4]);
                        int l4 = hex_val((unsigned char)p[5]);
                        if (l1 >= 0 && l2 >= 0 && l3 >= 0 && l4 >= 0) {
                            uint32_t u2 = (uint32_t)((l1 << 12) | (l2 << 8) | (l3 << 4) | l4);
                            if (u2 >= 0xDC00 && u2 <= 0xDFFF) {
                                uint32_t cp = 0x10000u + (((u1 - 0xD800u) << 10) | (u2 - 0xDC00u));
                                buf_append_utf8_cp(out, cp);
                                p += 6;
                                break;
                            }
                        }
                    }
                }
                /* Normal BMP or lone surrogate (stored as WTF-8 3-byte sequence) */
                buf_append_utf8_cp(out, u1);
                break;
            }
            default:
                return NULL;
        }
    }
    return NULL;
}

/* Fast key parser: zero-copy slice when ASCII & unescaped (99.999%), fallback to scratch Buf. */
static const char *js_parse_key(
    const char *p,
    const char *end,
    const char **out_k,
    size_t *out_klen,
    Buf *scratch,
    JsUtf8Mode mode
) {
    if (p >= end || *p != '"') return NULL;
    const char *s = p + 1;
    const char *q = s;
    while (q < end) {
        unsigned char c = (unsigned char)*q;
        if (c == '"') {
            *out_k = s;
            *out_klen = (size_t)(q - s);
            return q + 1;
        }
        if (c == '\\' || c < 0x20 || c >= 0x80) break;
        q++;
    }
    buf_clear(scratch);
    const char *after = js_parse_string(p, end, scratch, mode);
    if (!after) return NULL;
    *out_k = scratch->data ? scratch->data : "";
    *out_klen = scratch->len;
    return after;
}

static inline int js_key_eq(const char *k, size_t klen, const char *lit) {
    size_t n = strlen(lit);
    return klen == n && memcmp(k, lit, n) == 0;
}

static const char *js_skip_number(const char *p, const char *end) {
    if (p >= end) return NULL;
    if (*p == '-') p++;
    if (p >= end) return NULL;
    if (*p == '0') {
        p++;
    } else if (*p >= '1' && *p <= '9') {
        p++;
        while (p < end && *p >= '0' && *p <= '9') p++;
    } else {
        return NULL;
    }
    if (p < end && *p == '.') {
        p++;
        if (p >= end || *p < '0' || *p > '9') return NULL;
        while (p < end && *p >= '0' && *p <= '9') p++;
    }
    if (p < end && (*p == 'e' || *p == 'E')) {
        p++;
        if (p < end && (*p == '+' || *p == '-')) p++;
        if (p >= end || *p < '0' || *p > '9') return NULL;
        while (p < end && *p >= '0' && *p <= '9') p++;
    }
    return p;
}

static const char *js_skip_value(const char *p, const char *end, int depth) {
    if (depth > BR_JSON_MAX_DEPTH) return NULL;
    p = js_skip_ws(p, end);
    if (p >= end) return NULL;
    char c = *p;
    if (c == '"') {
        return js_skip_string(p, end);
    }
    if (c == '{') {
        p = js_skip_ws(p + 1, end);
        if (p < end && *p == '}') return p + 1;
        for (;;) {
            p = js_skip_string(p, end);
            if (!p) return NULL;
            p = js_skip_ws(p, end);
            if (p >= end || *p != ':') return NULL;
            p = js_skip_value(p + 1, end, depth + 1);
            if (!p) return NULL;
            p = js_skip_ws(p, end);
            if (p >= end) return NULL;
            if (*p == '}') return p + 1;
            if (*p != ',') return NULL;
            p = js_skip_ws(p + 1, end);
        }
    }
    if (c == '[') {
        p = js_skip_ws(p + 1, end);
        if (p < end && *p == ']') return p + 1;
        for (;;) {
            p = js_skip_value(p, end, depth + 1);
            if (!p) return NULL;
            p = js_skip_ws(p, end);
            if (p >= end) return NULL;
            if (*p == ']') return p + 1;
            if (*p != ',') return NULL;
            p = js_skip_ws(p + 1, end);
        }
    }
    if (c == 't') {
        if (end - p >= 4 && memcmp(p, "true", 4) == 0) return p + 4;
        return NULL;
    }
    if (c == 'f') {
        if (end - p >= 5 && memcmp(p, "false", 5) == 0) return p + 5;
        return NULL;
    }
    if (c == 'n') {
        if (end - p >= 4 && memcmp(p, "null", 4) == 0) return p + 4;
        return NULL;
    }
    if (c == '-' || (c >= '0' && c <= '9')) {
        return js_skip_number(p, end);
    }
    return NULL;
}

/* Parse a JSON number (int or float) or string into int64_t (matching Python int(x or 0)).
 * Also accepts null/false/true (null/false -> 0, true -> 1). Sets *ok=1 if valid JSON. */
static const char *js_parse_int_like(const char *p, const char *end, int64_t *out, int *is_strict_int, JsUtf8Mode mode) {
    *out = 0;
    if (is_strict_int) *is_strict_int = 0;
    p = js_skip_ws(p, end);
    if (p >= end) return NULL;
    char c = *p;
    if (c == 'n') {
        if (end - p >= 4 && memcmp(p, "null", 4) == 0) return p + 4;
        return NULL;
    }
    if (c == 't') {
        if (end - p >= 4 && memcmp(p, "true", 4) == 0) {
            *out = 1;
            return p + 4;
        }
        return NULL;
    }
    if (c == 'f') {
        if (end - p >= 5 && memcmp(p, "false", 5) == 0) return p + 5;
        return NULL;
    }
    if (c == '-' || (c >= '0' && c <= '9')) {
        const char *num_end = js_skip_number(p, end);
        if (!num_end) return NULL;
        int is_float = 0;
        for (const char *q = p; q < num_end; q++) {
            if (*q == '.' || *q == 'e' || *q == 'E') {
                is_float = 1;
                break;
            }
        }
        char tmp[128];
        size_t len = (size_t)(num_end - p);
        if (len >= sizeof(tmp)) {
            if (!is_float) return num_end;
            char *heap = br_strndup_safe(p, len);
            if (!heap) return NULL;
            double dv = strtod(heap, NULL);
            free(heap);
            *out = (int64_t)dv;
            return num_end;
        }
        memcpy(tmp, p, len);
        tmp[len] = '\0';
        if (!is_float) {
            *out = strtoll(tmp, NULL, 10);
            if (is_strict_int) *is_strict_int = 1;
        } else {
            double dv = strtod(tmp, NULL);
            *out = (int64_t)dv;
        }
        return num_end;
    }
    if (c == '"') {
        Buf sb;
        buf_init(&sb);
        const char *after = js_parse_string(p, end, &sb, mode);
        if (!after) {
            buf_free(&sb);
            return NULL;
        }
        if (sb.len > 0) {
            char *ep = NULL;
            long long lv = strtoll(sb.data, &ep, 10);
            if (ep && ep != sb.data) *out = (int64_t)lv;
        }
        buf_free(&sb);
        return after;
    }
    return js_skip_value(p, end, 1);
}

static const char *js_parse_double_like(const char *p, const char *end, double *out, int *has_val, JsUtf8Mode mode) {
    *out = 0.0;
    *has_val = 0;
    p = js_skip_ws(p, end);
    if (p >= end) return NULL;
    char c = *p;
    if (c == '-' || (c >= '0' && c <= '9')) {
        const char *num_end = js_skip_number(p, end);
        if (!num_end) return NULL;
        char tmp[128];
        size_t len = (size_t)(num_end - p);
        if (len < sizeof(tmp)) {
            memcpy(tmp, p, len);
            tmp[len] = '\0';
            *out = strtod(tmp, NULL);
            *has_val = 1;
        }
        return num_end;
    }
    if (c == '"') {
        Buf sb;
        buf_init(&sb);
        const char *after = js_parse_string(p, end, &sb, mode);
        if (!after) {
            buf_free(&sb);
            return NULL;
        }
        if (sb.len > 0) {
            char *ep = NULL;
            double dv = strtod(sb.data, &ep);
            if (ep && ep != sb.data) {
                while (*ep == ' ' || *ep == '\t') ep++;
                if (*ep == '\0' && isfinite(dv)) {
                    *out = dv;
                    *has_val = 1;
                }
            }
        }
        buf_free(&sb);
        return after;
    }
    return js_skip_value(p, end, 1);
}

/* Evaluate Python truthiness of any JSON value without copying it. */
static const char *js_parse_truthy(const char *p, const char *end, int *truthy, JsUtf8Mode mode) {
    *truthy = 0;
    p = js_skip_ws(p, end);
    if (p >= end) return NULL;
    char c = *p;
    if (c == 'n') {
        if (end - p >= 4 && memcmp(p, "null", 4) == 0) return p + 4;
        return NULL;
    }
    if (c == 'f') {
        if (end - p >= 5 && memcmp(p, "false", 5) == 0) return p + 5;
        return NULL;
    }
    if (c == 't') {
        if (end - p >= 4 && memcmp(p, "true", 4) == 0) {
            *truthy = 1;
            return p + 4;
        }
        return NULL;
    }
    if (c == '"') {
        const char *after = js_skip_string(p, end);
        if (!after) return NULL;
        *truthy = (after - p > 2);
        return after;
    }
    if (c == '[') {
        const char *q = js_skip_ws(p + 1, end);
        if (q < end && *q == ']') return q + 1;
        *truthy = 1;
        return js_skip_value(p, end, 1);
    }
    if (c == '{') {
        const char *q = js_skip_ws(p + 1, end);
        if (q < end && *q == '}') return q + 1;
        *truthy = 1;
        return js_skip_value(p, end, 1);
    }
    if (c == '-' || (c >= '0' && c <= '9')) {
        double dv = 0.0;
        int hv = 0;
        const char *after = js_parse_double_like(p, end, &dv, &hv, mode);
        if (!after) return NULL;
        *truthy = (hv && dv != 0.0);
        return after;
    }
    return NULL;
}

/* =========================================================================
 * Exact ISO-8601 & Numeric Timestamp Parser (matches schema.parse_iso_timestamp)
 * ========================================================================= */

static inline int is_leap_year(int y) {
    return (y % 4 == 0 && y % 100 != 0) || (y % 400 == 0);
}

static inline int days_in_month(int y, int m) {
    static const int dm[12] = {31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
    if (m < 1 || m > 12) return 0;
    if (m == 2 && is_leap_year(y)) return 29;
    return dm[m - 1];
}

/* Howard Hinnant's civil-from-days inverse: days since 1970-01-01. */
static inline int64_t days_from_civil(int64_t y, unsigned m, unsigned d) {
    y -= (m <= 2);
    const int64_t era = (y >= 0 ? y : y - 399) / 400;
    const unsigned yoe = (unsigned)(y - era * 400);
    const unsigned doy = (153 * (m + (m > 2 ? (unsigned)-3 : 9)) + 2) / 5 + d - 1;
    const unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    return era * 146097 + (int64_t)doe - 719468;
}

static inline int parse_2d(const char *s, int *out) {
    if (s[0] < '0' || s[0] > '9' || s[1] < '0' || s[1] > '9') return 0;
    *out = (s[0] - '0') * 10 + (s[1] - '0');
    return 1;
}

static inline int parse_4d(const char *s, int *out) {
    int a = 0, b = 0;
    if (!parse_2d(s, &a) || !parse_2d(s + 2, &b)) return 0;
    *out = a * 100 + b;
    return 1;
}

/* Matches lens_data.schema.parse_iso_timestamp(s) for ISO strings.
 * Returns 1 if parsed (writing *out_sec), 0 otherwise. */
static int parse_iso_timestamp_str(const char *s, size_t n, double *out_sec) {
    /* Strip leading/trailing whitespace */
    while (n > 0 && (*s == ' ' || *s == '\t' || *s == '\n' || *s == '\r')) { s++; n--; }
    while (n > 0 && (s[n - 1] == ' ' || s[n - 1] == '\t' || s[n - 1] == '\n' || s[n - 1] == '\r')) { n--; }
    if (n < 10) return 0;
    if (n >= 10 && memcmp(s, "0001-01-01", 10) == 0) return 0;

    int yr = 0, mo = 0, dy = 0, hr = 0, mn = 0, sc = 0;
    if (!parse_4d(s, &yr) || s[4] != '-' || !parse_2d(s + 5, &mo) || s[7] != '-' || !parse_2d(s + 8, &dy))
        return 0;
    if (mo < 1 || mo > 12 || dy < 1 || dy > days_in_month(yr, mo)) return 0;

    size_t pos = 10;
    int usec = 0;
    int tz_offset_sec = 0;
    if (pos < n) {
        if (s[pos] != 'T' && s[pos] != ' ') return 0;
        pos++;
        if (pos + 8 > n) return 0;
        if (!parse_2d(s + pos, &hr) || s[pos + 2] != ':' ||
            !parse_2d(s + pos + 3, &mn) || s[pos + 5] != ':' ||
            !parse_2d(s + pos + 6, &sc))
            return 0;
        if (hr < 0 || hr > 23 || mn < 0 || mn > 59 || sc < 0 || sc > 59) return 0;
        pos += 8;
        if (pos < n && s[pos] == '.') {
            pos++;
            size_t fstart = pos;
            int digits = 0;
            while (pos < n && s[pos] >= '0' && s[pos] <= '9') {
                if (digits < 6) {
                    usec = usec * 10 + (s[pos] - '0');
                    digits++;
                }
                pos++;
            }
            if (pos == fstart) return 0;
            while (digits < 6) {
                usec *= 10;
                digits++;
            }
        }
        if (pos < n) {
            if (s[pos] == 'Z' && pos + 1 == n) {
                tz_offset_sec = 0;
                pos++;
            } else if (s[pos] == '+' || s[pos] == '-') {
                int sign = (s[pos] == '+') ? 1 : -1;
                pos++;
                int tzh = 0, tzm = 0;
                if (pos + 5 == n && s[pos + 2] == ':') {
                    if (!parse_2d(s + pos, &tzh) || !parse_2d(s + pos + 3, &tzm)) return 0;
                    pos += 5;
                } else if (pos + 4 == n) {
                    if (!parse_2d(s + pos, &tzh) || !parse_2d(s + pos + 2, &tzm)) return 0;
                    pos += 4;
                } else {
                    return 0;
                }
                if (tzh > 23 || tzm > 59) return 0;
                tz_offset_sec = sign * (tzh * 3600 + tzm * 60);
            } else {
                return 0;
            }
        }
    }
    if (pos != n) return 0;
    int64_t days = days_from_civil((int64_t)yr, (unsigned)mo, (unsigned)dy);
    int64_t epoch_sec = days * 86400LL + (int64_t)hr * 3600LL + (int64_t)mn * 60LL + (int64_t)sc - (int64_t)tz_offset_sec;
    *out_sec = (double)epoch_sec + (double)usec / 1000000.0;
    return 1;
}

/* Parse a JSON timestamp value (number or ISO string) into milliseconds (usage_stats._parse_ts_ms). */
static const char *js_parse_ts_ms(const char *p, const char *end, int64_t *out_ms, JsUtf8Mode mode) {
    *out_ms = 0;
    p = js_skip_ws(p, end);
    if (p >= end) return NULL;
    char c = *p;
    if (c == '-' || (c >= '0' && c <= '9')) {
        double val = 0.0;
        int hv = 0;
        const char *after = js_parse_double_like(p, end, &val, &hv, mode);
        if (!after) return NULL;
        if (hv && val > 0.0) {
            *out_ms = (int64_t)(val > 1e12 ? val : val * 1000.0);
        }
        return after;
    }
    if (c == '"') {
        Buf sb;
        buf_init(&sb);
        const char *after = js_parse_string(p, end, &sb, mode);
        if (!after) {
            buf_free(&sb);
            return NULL;
        }
        double sec = 0.0;
        if (sb.len > 0 && parse_iso_timestamp_str(sb.data, sb.len, &sec) && sec > 0.0) {
            *out_ms = (int64_t)llrint(sec * 1000.0);
        }
        buf_free(&sb);
        return after;
    }
    return js_skip_value(p, end, 1);
}

/* =========================================================================
 * Read-Only File Mapping (O_RDONLY + mmap/MADV_SEQUENTIAL + pread fallback)
 * ========================================================================= */

typedef struct {
    const char *data;
    size_t      size;
    int         is_mmap;
    int         ok;
    struct stat st;
} MappedFile;

static inline int ascii_is_alnum(unsigned char c) {
    return (c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z');
}

static inline char ascii_tolower(unsigned char c) {
    return (c >= 'A' && c <= 'Z') ? (char)(c + ('a' - 'A')) : (char)c;
}

static int map_file_ro(const char *path, MappedFile *mf) {
    memset(mf, 0, sizeof(*mf));
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return -1;
    if (fstat(fd, &mf->st) != 0 || !S_ISREG(mf->st.st_mode)) {
        close(fd);
        return -1;
    }
    if (mf->st.st_size < 0) {
        close(fd);
        return -1;
    }
    mf->size = (size_t)mf->st.st_size;
    if (mf->size == 0) {
        close(fd);
        mf->data = NULL;
        mf->is_mmap = 0;
        mf->ok = 1;
        return 0;
    }
#ifdef F_RDAHEAD
    (void)fcntl(fd, F_RDAHEAD, 1);
#endif
    /* On macOS, read() into heap buffer avoids 16KB page-fault storms and munmap TLB shootdowns. */
    if (mf->size <= (128ULL * 1024ULL * 1024ULL)) {
        char *buf = (char *)malloc(mf->size);
        if (buf) {
            size_t off = 0;
            while (off < mf->size) {
                ssize_t r = read(fd, buf + off, mf->size - off);
                if (r < 0) {
                    if (errno == EINTR) continue;
                    free(buf);
                    close(fd);
                    return -1;
                }
                if (r == 0) break;
                off += (size_t)r;
            }
            close(fd);
            mf->data = buf;
            mf->size = off;
            mf->is_mmap = 0;
            mf->ok = 1;
            return 0;
        }
    }
    void *addr = mmap(NULL, mf->size, PROT_READ, MAP_PRIVATE, fd, 0);
    if (addr != MAP_FAILED) {
        (void)madvise(addr, mf->size, MADV_SEQUENTIAL);
        close(fd);
        mf->data = (const char *)addr;
        mf->is_mmap = 1;
        mf->ok = 1;
        return 0;
    }
    close(fd);
    return -1;
}

/* Per-worker reusable read buffer for SliceLineReader (eliminates per-slice mmap/munmap churn). */
typedef struct {
    char  *buf;
    size_t cap;
} SlrArena;

static void slr_arena_free(SlrArena *a) {
    if (a) {
        free(a->buf);
        a->buf = NULL;
        a->cap = 0;
    }
}

/* Streaming pread() line reader for chunked slices — zero mmap, zero vm_map_lock, zero TLB shootdowns. */
typedef struct {
    int       fd;
    size_t    file_size;
    size_t    nom_end;
    size_t    cur_off;   /* file offset of buf[pos] */
    size_t    read_off;  /* file offset for next pread() */
    char     *buf;
    size_t    cap;
    size_t    pos;
    size_t    scan_pos;  /* memchr('\n') watermark inside buf[pos..filled) */
    size_t    filled;
    int       eof;
    SlrArena *arena;     /* borrowed per-worker arena (NULL = owned by slr) */
} SliceLineReader;

static int slr_fill(SliceLineReader *r) {
    if (r->pos > 0) {
        size_t rem = r->filled - r->pos;
        if (rem > 0) memmove(r->buf, r->buf + r->pos, rem);
        r->scan_pos = (r->scan_pos > r->pos) ? (r->scan_pos - r->pos) : 0;
        r->filled = rem;
        r->pos = 0;
    }
    if (r->filled == r->cap) {
        size_t ncap = r->cap * 2;
        char *nb = (char *)realloc(r->buf, ncap);
        if (!nb) { r->eof = 1; return 0; }
        r->buf = nb;
        r->cap = ncap;
    }
    if (r->read_off >= r->file_size) return 0;
    size_t want = r->cap - r->filled;
    /* Cap per-pread transfer to L2-hot 512 KB and avoid reading megabytes past nom_end. */
    size_t max_io = 512 * 1024;
    if (want > max_io) want = max_io;
    if (r->read_off < r->nom_end) {
        size_t to_end = (r->nom_end - r->read_off) + 65536;
        if (want > to_end) want = to_end;
    }
    if (want > r->file_size - r->read_off) want = r->file_size - r->read_off;
    size_t got_total = 0;
    while (want > 0) {
        ssize_t n = pread(r->fd, r->buf + r->filled, want, (off_t)r->read_off);
        if (n < 0) {
            if (errno == EINTR) continue;
            r->eof = 1;
            return got_total > 0;
        }
        if (n == 0) break;
        r->filled += (size_t)n;
        r->read_off += (size_t)n;
        want -= (size_t)n;
        got_total += (size_t)n;
        break; /* one pread per refill */
    }
    return got_total > 0;
}

static int slr_init(SliceLineReader *r, SlrArena *arena, int fd, size_t file_size, size_t nom_start, size_t nom_end, int is_first, size_t chunk_cap) {
    memset(r, 0, sizeof(*r));
    r->fd = fd;
    r->file_size = file_size;
    r->nom_end = nom_end > file_size ? file_size : nom_end;
    size_t min_cap = chunk_cap >= 65536 ? chunk_cap : 65536;
    r->arena = arena;
    if (arena) {
        if (arena->cap < min_cap || !arena->buf) {
            char *nb = (char *)realloc(arena->buf, min_cap);
            if (!nb) { r->eof = 1; return 0; }
            arena->buf = nb;
            arena->cap = min_cap;
        }
        r->buf = arena->buf;
        r->cap = arena->cap;
    } else {
        r->cap = min_cap;
        r->buf = (char *)malloc(r->cap);
        if (!r->buf) { r->eof = 1; return 0; }
    }
    r->cur_off = nom_start;
    r->read_off = nom_start;
    if (nom_start >= r->nom_end) {
        r->eof = 1;
        return 1;
    }
    if (!is_first && nom_start > 0) {
        char prev_c = 0;
        ssize_t pr = pread(fd, &prev_c, 1, (off_t)(nom_start - 1));
        if (pr == 1 && prev_c != '\n') {
            /* Skip partial line owned by previous slice */
            for (;;) {
                if (r->pos < r->filled) {
                    const char *nl = (const char *)memchr(r->buf + r->pos, '\n', r->filled - r->pos);
                    if (nl) {
                        size_t adv = (size_t)(nl - (r->buf + r->pos)) + 1;
                        r->pos += adv;
                        r->scan_pos = r->pos;
                        r->cur_off += adv;
                        if (r->cur_off >= r->nom_end) r->eof = 1;
                        break;
                    }
                    r->cur_off += (r->filled - r->pos);
                    r->pos = r->filled;
                    r->scan_pos = r->pos;
                    if (r->cur_off >= r->nom_end) { r->eof = 1; break; }
                }
                if (!slr_fill(r)) { r->eof = 1; break; }
            }
        }
    }
    return 1;
}

static void slr_free(SliceLineReader *r) {
    if (r->arena) {
        /* Return possibly-grown buffer back to worker arena without freeing. */
        r->arena->buf = r->buf;
        r->arena->cap = r->cap;
    } else {
        free(r->buf);
    }
    memset(r, 0, sizeof(*r));
}

static int slr_next_line(SliceLineReader *r, const char **out_line, size_t *out_len, size_t *out_start) {
    if (r->eof || r->cur_off >= r->nom_end) return 0;
    if (r->scan_pos < r->pos) r->scan_pos = r->pos;
    for (;;) {
        if (r->scan_pos < r->filled) {
            const char *nl = (const char *)memchr(r->buf + r->scan_pos, '\n', r->filled - r->scan_pos);
            if (nl) {
                size_t len = (size_t)(nl - (r->buf + r->pos)) + 1;
                *out_line = r->buf + r->pos;
                *out_len = len;
                *out_start = r->cur_off;
                r->pos += len;
                r->scan_pos = r->pos;
                r->cur_off += len;
                return 1;
            }
            r->scan_pos = r->filled;
        }
        if (!slr_fill(r)) {
            if (r->pos < r->filled) {
                size_t len = r->filled - r->pos;
                *out_line = r->buf + r->pos;
                *out_len = len;
                *out_start = r->cur_off;
                r->pos = r->filled;
                r->scan_pos = r->pos;
                r->cur_off += len;
                r->eof = 1;
                return 1;
            }
            r->eof = 1;
            return 0;
        }
    }
}

static void unmap_file_ro(MappedFile *mf) {
    if (!mf->ok) return;
    if (mf->data) {
        if (mf->is_mmap) {
            munmap((void *)mf->data, mf->size);
        } else {
            free((void *)mf->data);
        }
    }
    memset(mf, 0, sizeof(*mf));
}

/* =========================================================================
 * Lightweight Atomic-Queue POSIX Thread Pool
 * ========================================================================= */

typedef void (*WorkFn)(size_t task_idx, void *ctx, SlrArena *arena);

typedef struct {
    WorkFn         fn;
    void          *ctx;
    size_t         total_tasks;
    _Atomic size_t next_task;
} WorkPool;

static void *work_pool_worker(void *arg) {
    WorkPool *wp = (WorkPool *)arg;
    SlrArena arena = {NULL, 0};
    for (;;) {
        size_t idx = atomic_fetch_add_explicit(&wp->next_task, 1, memory_order_relaxed);
        if (idx >= wp->total_tasks) break;
        wp->fn(idx, wp->ctx, &arena);
    }
    slr_arena_free(&arena);
    return NULL;
}

static void run_parallel(size_t total_tasks, int max_threads, WorkFn fn, void *ctx) {
    if (total_tasks == 0) return;
    if (max_threads < 1) max_threads = 1;
    if (max_threads > 16) max_threads = 16;
    size_t n_threads = (size_t)max_threads;
    if (n_threads > total_tasks) n_threads = total_tasks;

    if (n_threads <= 1) {
        SlrArena arena = {NULL, 0};
        for (size_t i = 0; i < total_tasks; i++) fn(i, ctx, &arena);
        slr_arena_free(&arena);
        return;
    }

    WorkPool wp;
    wp.fn = fn;
    wp.ctx = ctx;
    wp.total_tasks = total_tasks;
    atomic_init(&wp.next_task, 0);

    pthread_t tids[16];
    size_t spawned = 0;
    for (size_t i = 0; i + 1 < n_threads; i++) {
        if (pthread_create(&tids[spawned], NULL, work_pool_worker, &wp) == 0) {
            spawned++;
        }
    }
    /* Main thread participates in work queue */
    work_pool_worker(&wp);
    for (size_t i = 0; i < spawned; i++) {
        pthread_join(tids[i], NULL);
    }
}

/* =========================================================================
 * Kernel 4A: br_stat_verify_batch
 * Input: JSON array of paths OR {"paths":[...], "follow_symlinks":true, "realpath":false}
 * Output: JSON array of null or [dev, ino, mtime_ns, size, kind] (or [real, dev, ino, mtime_ns, size, kind])
 * ========================================================================= */

typedef struct {
    char **items;
    size_t len;
    size_t cap;
} StrVec;

static void strvec_init(StrVec *v) { v->items = NULL; v->len = 0; v->cap = 0; }

static void strvec_free(StrVec *v) {
    for (size_t i = 0; i < v->len; i++) free(v->items[i]);
    free(v->items);
    v->items = NULL; v->len = 0; v->cap = 0;
}

static int strvec_push(StrVec *v, const char *s, size_t n) {
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : 16;
        char **ni = (char **)realloc(v->items, nc * sizeof(char *));
        if (!ni) return 0;
        v->items = ni;
        v->cap = nc;
    }
    char *cp = br_strndup_safe(s, n);
    if (!cp) return 0;
    v->items[v->len++] = cp;
    return 1;
}

static const char *js_parse_str_array(const char *p, const char *end, StrVec *out, JsUtf8Mode mode) {
    p = js_skip_ws(p, end);
    if (p >= end || *p != '[') return NULL;
    p = js_skip_ws(p + 1, end);
    if (p < end && *p == ']') return p + 1;
    Buf tmp;
    buf_init(&tmp);
    for (;;) {
        p = js_skip_ws(p, end);
        buf_clear(&tmp);
        p = js_parse_string(p, end, &tmp, mode);
        if (!p) { buf_free(&tmp); return NULL; }
        if (!strvec_push(out, tmp.data ? tmp.data : "", tmp.len)) { buf_free(&tmp); return NULL; }
        p = js_skip_ws(p, end);
        if (p >= end) { buf_free(&tmp); return NULL; }
        if (*p == ']') { buf_free(&tmp); return p + 1; }
        if (*p != ',') { buf_free(&tmp); return NULL; }
        p++;
    }
}

typedef struct {
    int       ok;
    int       err_kind; /* 0=ok, 1=ENOENT (missing), 2=other OSError */
    char     *real_path;
    int64_t   dev;
    uint64_t  ino;
    int64_t   mtime_ns;
    int64_t   size;
    int       kind;
    int64_t   mode;
    int       readable;
} StatVerifyRec;

typedef struct {
    const StrVec  *paths;
    int            follow_symlinks;
    int            do_realpath;
    int            check_readable;
    uid_t          my_uid;
    uid_t          my_euid;
    StatVerifyRec *recs;
} StatVerifyCtx;

#define BR_STAT_VERIFY_BLOCK 32

static void stat_verify_block_fn(size_t block_idx, void *vctx, SlrArena *arena) {
    (void)arena;
    StatVerifyCtx *ctx = (StatVerifyCtx *)vctx;
    size_t start = block_idx * BR_STAT_VERIFY_BLOCK;
    size_t end = start + BR_STAT_VERIFY_BLOCK;
    if (end > ctx->paths->len) end = ctx->paths->len;
    char rp_buf[PATH_MAX];
    int can_fast_owner = (ctx->my_uid != 0 && ctx->my_uid == ctx->my_euid);
    for (size_t i = start; i < end; i++) {
        const char *pt = ctx->paths->items[i];
        const char *stat_target = pt;
        StatVerifyRec *rec = &ctx->recs[i];
        if (ctx->do_realpath) {
            if (!realpath(pt, rp_buf)) {
                rec->err_kind = (errno == ENOENT) ? 1 : 2;
                continue;
            }
            stat_target = rp_buf;
        }
        struct stat st;
        int rc = ctx->follow_symlinks ? stat(stat_target, &st) : lstat(stat_target, &st);
        if (rc != 0) {
            rec->err_kind = (errno == ENOENT) ? 1 : 2;
            continue;
        }
        int kind = 0;
        if (S_ISREG(st.st_mode)) kind = 1;
        else if (S_ISDIR(st.st_mode)) kind = 2;
        else if (S_ISLNK(st.st_mode)) kind = 3;

        if (ctx->do_realpath) {
            rec->real_path = br_strdup_safe(stat_target);
            if (!rec->real_path) {
                rec->err_kind = 2;
                continue;
            }
        }
        rec->ok = 1;
        rec->dev = (int64_t)st.st_dev;
        rec->ino = (uint64_t)st.st_ino;
        rec->mtime_ns = BR_STAT_MTIME_NS(st);
        rec->size = (int64_t)st.st_size;
        rec->kind = kind;
        if (ctx->check_readable) {
            rec->mode = (int64_t)st.st_mode;
            int is_dir = S_ISDIR(st.st_mode);
            mode_t need_bits = is_dir ? (S_IRUSR | S_IXUSR) : S_IRUSR;
            /* Fast-path owner POSIX bits to avoid macOS kauth access() lock storm across 8 threads;
             * fall back to exact kernel access() whenever owner bits are cleared (chmod 000/0444),
             * non-owned, or root. */
            if (can_fast_owner && st.st_uid == ctx->my_uid && (st.st_mode & need_bits) == need_bits) {
                rec->readable = 1;
            } else {
                int amode = is_dir ? (R_OK | X_OK) : R_OK;
                rec->readable = (access(stat_target, amode) == 0) ? 1 : 0;
            }
        }
    }
}

BR_EXPORT int br_stat_verify_batch(const char *paths_json, char **out_json) {
    if (!paths_json || !out_json) return -1;
    *out_json = NULL;

    const char *p = paths_json;
    const char *end = paths_json + strlen(paths_json);
    p = js_skip_ws(p, end);
    if (p >= end) return -1;

    StrVec paths;
    strvec_init(&paths);
    int follow_symlinks = 1;
    int do_realpath = 0;
    int check_readable = 0;

    if (*p == '[') {
        p = js_parse_str_array(p, end, &paths, JS_UTF8_STRICT);
        if (!p) { strvec_free(&paths); return -1; }
    } else if (*p == '{') {
        p = js_skip_ws(p + 1, end);
        Buf kbuf;
        buf_init(&kbuf);
        if (p < end && *p != '}') {
            for (;;) {
                const char *k = NULL; size_t klen = 0;
                p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_STRICT);
                if (!p) { buf_free(&kbuf); strvec_free(&paths); return -1; }
                p = js_skip_ws(p, end);
                if (p >= end || *p != ':') { buf_free(&kbuf); strvec_free(&paths); return -1; }
                p = js_skip_ws(p + 1, end);
                if (js_key_eq(k, klen, "paths")) {
                    p = js_parse_str_array(p, end, &paths, JS_UTF8_STRICT);
                } else if (js_key_eq(k, klen, "follow_symlinks")) {
                    p = js_parse_truthy(p, end, &follow_symlinks, JS_UTF8_STRICT);
                } else if (js_key_eq(k, klen, "realpath")) {
                    p = js_parse_truthy(p, end, &do_realpath, JS_UTF8_STRICT);
                } else if (js_key_eq(k, klen, "check_readable")) {
                    p = js_parse_truthy(p, end, &check_readable, JS_UTF8_STRICT);
                } else {
                    p = js_skip_value(p, end, 1);
                }
                if (!p) { buf_free(&kbuf); strvec_free(&paths); return -1; }
                p = js_skip_ws(p, end);
                if (p >= end) { buf_free(&kbuf); strvec_free(&paths); return -1; }
                if (*p == '}') { p++; break; }
                if (*p != ',') { buf_free(&kbuf); strvec_free(&paths); return -1; }
                p = js_skip_ws(p + 1, end);
            }
        }
        buf_free(&kbuf);
    } else {
        strvec_free(&paths);
        return -1;
    }

    StatVerifyRec *recs = NULL;
    if (paths.len > 0) {
        recs = (StatVerifyRec *)calloc(paths.len, sizeof(StatVerifyRec));
        if (!recs) {
            strvec_free(&paths);
            return -1;
        }
        StatVerifyCtx svctx = {&paths, follow_symlinks, do_realpath, check_readable, getuid(), geteuid(), recs};
        size_t n_blocks = (paths.len + BR_STAT_VERIFY_BLOCK - 1) / BR_STAT_VERIFY_BLOCK;
        int n_thr = (paths.len >= 64) ? 8 : 1;
        run_parallel(n_blocks, n_thr, stat_verify_block_fn, &svctx);
    }

    Buf out;
    buf_init(&out);
    buf_reserve(&out, paths.len * (check_readable ? 64 : 48) + 16);
    buf_push(&out, '[');

    for (size_t i = 0; i < paths.len; i++) {
        if (i > 0) buf_push(&out, ',');
        StatVerifyRec *rec = &recs[i];
        if (!rec->ok) {
            if (check_readable && rec->err_kind == 2) {
                if (do_realpath) buf_append_cstr(&out, "[\"\",0,0,-1,-1,-1,-1,0]");
                else buf_append_cstr(&out, "[0,0,-1,-1,-1,-1,0]");
            } else {
                buf_append(&out, "null", 4);
            }
            continue;
        }
        buf_push(&out, '[');
        if (do_realpath) {
            buf_append_json_cstr(&out, rec->real_path ? rec->real_path : "");
            buf_push(&out, ',');
        }
        buf_append_i64(&out, rec->dev);
        buf_push(&out, ',');
        buf_append_u64(&out, rec->ino);
        buf_push(&out, ',');
        buf_append_i64(&out, rec->mtime_ns);
        buf_push(&out, ',');
        buf_append_i64(&out, rec->size);
        buf_push(&out, ',');
        buf_append_i64(&out, (int64_t)rec->kind);
        if (check_readable) {
            buf_push(&out, ',');
            buf_append_i64(&out, rec->mode);
            buf_push(&out, ',');
            buf_append_i64(&out, (int64_t)rec->readable);
        }
        buf_push(&out, ']');
    }
    buf_push(&out, ']');

    if (recs) {
        if (do_realpath) {
            for (size_t i = 0; i < paths.len; i++) free(recs[i].real_path);
        }
        free(recs);
    }
    strvec_free(&paths);

    if (out.oom) {
        buf_free(&out);
        return -1;
    }
    *out_json = out.data;
    return 0;
}

/* =========================================================================
 * Kernel 4C: backread_verify_stat_sigs_bin
 * Zero-JSON, zero-allocation binary stat-signature verifier (GCD dispatch_apply_f
 * across 4 chunks on macOS for count >= 128).
 * flags:
 *   1  = check_ino
 *   2  = check_mode
 *   4  = check_readable
 *   8  = use_lstat_for_reg (lstat iff (exp_mode[i] & S_IFMT) == S_IFREG, else stat)
 *   16 = use_lstat_all
 *   32 = allow_err_match
 * ========================================================================= */

typedef struct {
    const char * const *paths;
    const int64_t      *exp_ino;
    const int64_t      *exp_mtime_ns;
    const int64_t      *exp_size;
    const int32_t      *exp_mode;
    const int8_t       *exp_rd;
    size_t              count;
    uint32_t            flags;
    uid_t               euid;
    _Atomic int         ok;
} BinStatVerifyCtx;

static void verify_stat_sigs_range(BinStatVerifyCtx *ctx, size_t start, size_t end) {
    const uint32_t flags = ctx->flags;
    const int chk_ino  = (flags & 1u) != 0;
    const int chk_mode = (flags & 2u) != 0;
    const int chk_rd   = (flags & 4u) != 0;
    const int lstat_reg = (flags & 8u) != 0;
    const int lstat_all = (flags & 16u) != 0;
    const int allow_err = (flags & 32u) != 0;
    const uid_t euid = ctx->euid;

    for (size_t i = start; i < end; i++) {
        if ((i & 15u) == 0 && atomic_load_explicit(&ctx->ok, memory_order_relaxed) == 0) {
            return;
        }
        const char *pt = ctx->paths[i];
        if (!pt) {
            atomic_store_explicit(&ctx->ok, 0, memory_order_relaxed);
            return;
        }
        int reg_lstat = (!lstat_all && lstat_reg && ctx->exp_mode != NULL &&
                         (((mode_t)ctx->exp_mode[i] & S_IFMT) == S_IFREG));
        struct stat st;
        int rc = (lstat_all || reg_lstat) ? lstat(pt, &st) : stat(pt, &st);
        if (rc != 0) {
            int err = errno;
            if (err == ENOENT || err == ENOTDIR) {
                int match_missing = (ctx->exp_mtime_ns[i] == 0 && ctx->exp_size[i] == 0 &&
                                     (!chk_ino  || ctx->exp_ino[i] == 0) &&
                                     (!chk_mode || ctx->exp_mode[i] == 0) &&
                                     (!chk_rd   || ctx->exp_rd[i] == 0));
                int match_notdir_err = (err == ENOTDIR && allow_err &&
                                        ctx->exp_mtime_ns[i] == -1 && ctx->exp_size[i] == -1 &&
                                        (!chk_ino  || ctx->exp_ino[i] == -1) &&
                                        (!chk_mode || ctx->exp_mode[i] == -1) &&
                                        (!chk_rd   || ctx->exp_rd[i] == 0));
                if (match_missing || match_notdir_err) continue;
            } else if (allow_err) {
                if (ctx->exp_mtime_ns[i] == -1 && ctx->exp_size[i] == -1 &&
                    (!chk_ino  || ctx->exp_ino[i] == -1) &&
                    (!chk_mode || ctx->exp_mode[i] == -1) &&
                    (!chk_rd   || ctx->exp_rd[i] == 0)) {
                    continue;
                }
            }
            atomic_store_explicit(&ctx->ok, 0, memory_order_relaxed);
            return;
        }

        if (reg_lstat && S_ISLNK(st.st_mode)) {
            atomic_store_explicit(&ctx->ok, 0, memory_order_relaxed);
            return;
        }
        if (BR_STAT_MTIME_NS(st) != ctx->exp_mtime_ns[i] || (int64_t)st.st_size != ctx->exp_size[i]) {
            atomic_store_explicit(&ctx->ok, 0, memory_order_relaxed);
            return;
        }
        if (chk_ino && (int64_t)(uint64_t)st.st_ino != ctx->exp_ino[i]) {
            atomic_store_explicit(&ctx->ok, 0, memory_order_relaxed);
            return;
        }
        if (chk_mode && (int32_t)st.st_mode != ctx->exp_mode[i]) {
            atomic_store_explicit(&ctx->ok, 0, memory_order_relaxed);
            return;
        }
        if (chk_rd) {
            int is_dir = S_ISDIR(st.st_mode);
            mode_t need = is_dir ? (S_IRUSR | S_IXUSR) : S_IRUSR;
            int8_t rd;
            if (euid > 0 && st.st_uid == euid) {
                rd = ((st.st_mode & need) == need) ? 1 : 0;
            } else {
                rd = (access(pt, is_dir ? (R_OK | X_OK) : R_OK) == 0) ? 1 : 0;
            }
            if (rd != ctx->exp_rd[i]) {
                atomic_store_explicit(&ctx->ok, 0, memory_order_relaxed);
                return;
            }
        }
    }
}

#if defined(__APPLE__)
static void verify_stat_sigs_gcd_cb(void *vctx, size_t chunk) {
    BinStatVerifyCtx *ctx = (BinStatVerifyCtx *)vctx;
    if (atomic_load_explicit(&ctx->ok, memory_order_relaxed) == 0) return;
    size_t start = (chunk * ctx->count) / 4u;
    size_t end   = ((chunk + 1u) * ctx->count) / 4u;
    verify_stat_sigs_range(ctx, start, end);
}
#endif

BR_EXPORT int backread_verify_stat_sigs_bin(
    const char * const *paths,
    const int64_t *exp_ino,
    const int64_t *exp_mtime_ns,
    const int64_t *exp_size,
    const int32_t *exp_mode,
    const int8_t  *exp_rd,
    int32_t count,
    uint32_t flags
) {
    if (count == 0) return 1;
    if (count < 0 || !paths || !exp_mtime_ns || !exp_size) return 0;
    if ((flags & 1u) && !exp_ino) return 0;
    if (((flags & 2u) || (flags & 8u)) && !exp_mode) return 0;
    if ((flags & 4u) && !exp_rd) return 0;

    BinStatVerifyCtx ctx;
    ctx.paths = paths;
    ctx.exp_ino = exp_ino;
    ctx.exp_mtime_ns = exp_mtime_ns;
    ctx.exp_size = exp_size;
    ctx.exp_mode = exp_mode;
    ctx.exp_rd = exp_rd;
    ctx.count = (size_t)count;
    ctx.flags = flags;
    ctx.euid = geteuid();
    atomic_init(&ctx.ok, 1);

#if defined(__APPLE__)
    if (count >= 128) {
        dispatch_apply_f(4u, dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), &ctx, verify_stat_sigs_gcd_cb);
        return atomic_load_explicit(&ctx.ok, memory_order_relaxed);
    }
#endif
    verify_stat_sigs_range(&ctx, 0, (size_t)count);
    return atomic_load_explicit(&ctx.ok, memory_order_relaxed);
}

/* =========================================================================
 * Kernel 4B: br_scandir_stat_batch
 * Fast parallel APFS d_type + fstatat(dirfd) recursive directory walker.
 * ========================================================================= */

static int has_any_suffix(const char *name, size_t nlen, const StrVec *suffixes) {
    if (suffixes->len == 0) return 1;
    for (size_t i = 0; i < suffixes->len; i++) {
        const char *sf = suffixes->items[i];
        size_t slen = strlen(sf);
        if (slen <= nlen && memcmp(name + nlen - slen, sf, slen) == 0) return 1;
    }
    return 0;
}

static int in_strvec(const char *name, const StrVec *vec) {
    for (size_t i = 0; i < vec->len; i++) {
        if (strcmp(name, vec->items[i]) == 0) return 1;
    }
    return 0;
}

typedef struct {
    char *path;
    int   depth;
} DirStackItem;

typedef struct {
    size_t root_idx;
    char  *path;
    int    depth;
    Buf    fbuf;
    Buf    dbuf;
    int    oom;
} ScandirTask;

typedef struct {
    ScandirTask  *tasks;
    const StrVec *suffixes;
    const StrVec *skip_dirs;
    int64_t       max_depth;
    int           include_dirs;
    int           stat_files;
    int           follow_file_symlinks;
    int           include_mode;
} ScandirCtx;

static void scandir_emit_dir(Buf *dbuf, size_t ri, const char *path, size_t plen, int depth, const struct stat *dst, int have_dst, int include_mode) {
    if (dbuf->len > 0) buf_push(dbuf, ',');
    buf_push(dbuf, '[');
    buf_append_u64(dbuf, (uint64_t)ri);
    buf_push(dbuf, ',');
    buf_append_json_str(dbuf, path, plen);
    buf_push(dbuf, ',');
    buf_append_i64(dbuf, (int64_t)depth);
    buf_push(dbuf, ',');
    buf_append_i64(dbuf, have_dst ? (int64_t)dst->st_dev : 0);
    buf_push(dbuf, ',');
    buf_append_u64(dbuf, have_dst ? (uint64_t)dst->st_ino : 0);
    buf_push(dbuf, ',');
    buf_append_i64(dbuf, have_dst ? BR_STAT_MTIME_NS(*dst) : 0);
    if (include_mode) {
        buf_push(dbuf, ',');
        buf_append_i64(dbuf, have_dst ? (int64_t)dst->st_mode : 0);
    }
    buf_push(dbuf, ']');
}

static void scandir_emit_file(Buf *fbuf, size_t ri, const char *path, size_t plen, const struct stat *fst, int have_st, int is_lnk, int include_mode) {
    if (fbuf->len > 0) buf_push(fbuf, ',');
    buf_push(fbuf, '[');
    buf_append_u64(fbuf, (uint64_t)ri);
    buf_push(fbuf, ',');
    buf_append_json_str(fbuf, path, plen);
    buf_push(fbuf, ',');
    buf_append_i64(fbuf, have_st ? (int64_t)fst->st_dev : 0);
    buf_push(fbuf, ',');
    buf_append_u64(fbuf, have_st ? (uint64_t)fst->st_ino : 0);
    buf_push(fbuf, ',');
    buf_append_i64(fbuf, have_st ? BR_STAT_MTIME_NS(*fst) : 0);
    buf_push(fbuf, ',');
    buf_append_i64(fbuf, have_st ? (int64_t)fst->st_size : 0);
    buf_push(fbuf, ',');
    buf_append_i64(fbuf, is_lnk ? 1 : 0);
    if (include_mode) {
        buf_push(fbuf, ',');
        buf_append_i64(fbuf, have_st ? (int64_t)fst->st_mode : 0);
    }
    buf_push(fbuf, ']');
}

static int scandir_scan_one_dir(
    size_t ri,
    const char *cur_dir,
    int cur_depth,
    const StrVec *suffixes,
    const StrVec *skip_dirs,
    int64_t max_depth,
    int include_dirs,
    int stat_files,
    int follow_file_symlinks,
    int include_mode,
    Buf *fbuf,
    Buf *dbuf,
    Buf *fullpath,
    DirStackItem **stack_ptr,
    size_t *sp_ptr,
    size_t *scap_ptr
) {
    size_t cur_len = strlen(cur_dir);
    int need_slash = (cur_len == 0 || cur_dir[cur_len - 1] != '/');

#if defined(__APPLE__)
    {
        /* macOS APFS fast path: getattrlistbulk() fetches name + objtype + dev + ino + mtime_ns + mode + size
         * for ~100 entries per single syscall, eliminating thousands of per-file stat() syscalls! */
        int dfd = open(cur_dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
        if (dfd < 0) return 1;

        struct attrlist al;
        memset(&al, 0, sizeof(al));
        al.bitmapcount = ATTR_BIT_MAP_COUNT;
        al.commonattr = ATTR_CMN_RETURNED_ATTRS | ATTR_CMN_NAME | ATTR_CMN_DEVID |
                        ATTR_CMN_OBJTYPE | ATTR_CMN_MODTIME | ATTR_CMN_FILEID;
        if (include_mode) al.commonattr |= ATTR_CMN_ACCESSMASK;
        al.fileattr = ATTR_FILE_DATALENGTH;

        char bbuf[32768] __attribute__((aligned(8)));
        int bulk_supported = 1;
        int any_read = 0;

        for (;;) {
            int cnt = getattrlistbulk(dfd, &al, bbuf, sizeof(bbuf), 0);
            if (cnt == 0) break;
            if (cnt < 0) {
                if (errno == EINTR) continue;
                if (!any_read) bulk_supported = 0;
                break;
            }
            any_read = 1;
            const char *p = bbuf;
            const char *bend = bbuf + sizeof(bbuf);
            for (int i = 0; i < cnt; i++) {
                if (p + 4 + sizeof(attribute_set_t) > bend) break;
                uint32_t rec_len = 0;
                memcpy(&rec_len, p, 4);
                if (rec_len < 4 + sizeof(attribute_set_t) || p + rec_len > bend) break;
                const char *rec_end = p + rec_len;
                const char *f = p + 4;

                attribute_set_t ret;
                memcpy(&ret, f, sizeof(ret));
                f += sizeof(ret);

                const char *name = NULL;
                if ((ret.commonattr & ATTR_CMN_NAME) && f + sizeof(attrreference_t) <= rec_end) {
                    attrreference_t nr;
                    memcpy(&nr, f, sizeof(nr));
                    if (nr.attr_dataoffset >= 0 && f + nr.attr_dataoffset < rec_end) {
                        name = f + nr.attr_dataoffset;
                    }
                    f += sizeof(nr);
                }
                dev_t dev = 0;
                int has_dev = 0;
                if ((ret.commonattr & ATTR_CMN_DEVID) && f + sizeof(dev_t) <= rec_end) {
                    memcpy(&dev, f, sizeof(dev_t));
                    f += sizeof(dev_t);
                    has_dev = 1;
                }
                fsobj_type_t otype = VNON;
                int has_type = 0;
                if ((ret.commonattr & ATTR_CMN_OBJTYPE) && f + sizeof(fsobj_type_t) <= rec_end) {
                    memcpy(&otype, f, sizeof(fsobj_type_t));
                    f += sizeof(fsobj_type_t);
                    has_type = 1;
                }
                struct timespec mt = {0, 0};
                int has_mt = 0;
                if ((ret.commonattr & ATTR_CMN_MODTIME) && f + sizeof(struct timespec) <= rec_end) {
                    memcpy(&mt, f, sizeof(struct timespec));
                    f += sizeof(struct timespec);
                    has_mt = 1;
                }
                uint32_t acc_mode = 0;
                int has_mode = 0;
                if ((ret.commonattr & ATTR_CMN_ACCESSMASK) && f + sizeof(uint32_t) <= rec_end) {
                    memcpy(&acc_mode, f, sizeof(uint32_t));
                    f += sizeof(uint32_t);
                    has_mode = 1;
                }
                uint64_t ino = 0;
                int has_ino = 0;
                if ((ret.commonattr & ATTR_CMN_FILEID) && f + sizeof(uint64_t) <= rec_end) {
                    memcpy(&ino, f, sizeof(uint64_t));
                    f += sizeof(uint64_t);
                    has_ino = 1;
                }
                off_t fsize = 0;
                int has_sz = 0;
                if ((ret.fileattr & ATTR_FILE_DATALENGTH) && f + sizeof(off_t) <= rec_end) {
                    memcpy(&fsize, f, sizeof(off_t));
                    f += sizeof(off_t);
                    has_sz = 1;
                }
                p = rec_end;

                if (!name || name[0] == '\0') continue;
                if (name[0] == '.' && (name[1] == '\0' || (name[1] == '.' && name[2] == '\0'))) continue;
                size_t nlen = strlen(name);

                int is_dir = 0, is_reg = 0, is_lnk = 0;
                if (has_type) {
                    if (otype == VDIR) is_dir = 1;
                    else if (otype == VREG) is_reg = 1;
                    else if (otype == VLNK) is_lnk = 1;
                } else {
                    struct stat lst;
                    if (fstatat(dfd, name, &lst, AT_SYMLINK_NOFOLLOW) == 0) {
                        if (S_ISDIR(lst.st_mode)) is_dir = 1;
                        else if (S_ISREG(lst.st_mode)) is_reg = 1;
                        else if (S_ISLNK(lst.st_mode)) is_lnk = 1;
                    }
                }

                if (is_dir) {
                    if (in_strvec(name, skip_dirs)) continue;
                    buf_clear(fullpath);
                    buf_append(fullpath, cur_dir, cur_len);
                    if (need_slash) buf_push(fullpath, '/');
                    buf_append(fullpath, name, nlen);
                    if (fullpath->oom) { close(dfd); return 0; }

                    if (include_dirs) {
                        struct stat dst;
                        int have_dst = 0;
                        if (has_dev && has_ino && has_mt && (!include_mode || has_mode)) {
                            memset(&dst, 0, sizeof(dst));
                            dst.st_dev = dev;
                            dst.st_ino = (ino_t)ino;
                            dst.st_mtimespec = mt;
                            dst.st_mode = (mode_t)acc_mode;
                            have_dst = 1;
                        } else {
                            have_dst = (fstatat(dfd, name, &dst, 0) == 0);
                        }
                        scandir_emit_dir(dbuf, ri, fullpath->data, fullpath->len, cur_depth + 1, &dst, have_dst, include_mode);
                    }
                    if (max_depth < 0 || cur_depth < (int)max_depth) {
                        if (*sp_ptr == *scap_ptr) {
                            size_t nc = *scap_ptr ? (*scap_ptr) * 2 : 64;
                            DirStackItem *ns = (DirStackItem *)realloc(*stack_ptr, nc * sizeof(DirStackItem));
                            if (!ns) { close(dfd); return 0; }
                            *stack_ptr = ns;
                            *scap_ptr = nc;
                        }
                        (*stack_ptr)[*sp_ptr].path = br_strndup_safe(fullpath->data, fullpath->len);
                        (*stack_ptr)[*sp_ptr].depth = cur_depth + 1;
                        if (!(*stack_ptr)[*sp_ptr].path) { close(dfd); return 0; }
                        (*sp_ptr)++;
                    }
                } else if (is_reg || (is_lnk && follow_file_symlinks)) {
                    if (!has_any_suffix(name, nlen, suffixes)) continue;
                    struct stat fst;
                    int have_st = 0;
                    if (is_lnk) {
                        if (fstatat(dfd, name, &fst, 0) != 0 || !S_ISREG(fst.st_mode)) continue;
                        have_st = 1;
                    } else if (stat_files) {
                        if (has_dev && has_ino && has_mt && has_sz && (!include_mode || has_mode)) {
                            memset(&fst, 0, sizeof(fst));
                            fst.st_dev = dev;
                            fst.st_ino = (ino_t)ino;
                            fst.st_mtimespec = mt;
                            fst.st_size = fsize;
                            fst.st_mode = (mode_t)acc_mode;
                            have_st = 1;
                        } else {
                            if (fstatat(dfd, name, &fst, 0) != 0 || !S_ISREG(fst.st_mode)) continue;
                            have_st = 1;
                        }
                    }
                    buf_clear(fullpath);
                    buf_append(fullpath, cur_dir, cur_len);
                    if (need_slash) buf_push(fullpath, '/');
                    buf_append(fullpath, name, nlen);
                    if (fullpath->oom) { close(dfd); return 0; }
                    scandir_emit_file(fbuf, ri, fullpath->data, fullpath->len, &fst, have_st, is_lnk, include_mode);
                }
            }
        }
        close(dfd);
        if (bulk_supported) return (!fbuf->oom && !dbuf->oom);
    }
#endif

    DIR *dir = opendir(cur_dir);
    if (!dir) return 1;
    int dfd = dirfd(dir);

    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        const char *name = ent->d_name;
        if (name[0] == '.' && (name[1] == '\0' || (name[1] == '.' && name[2] == '\0')))
            continue;
        size_t nlen = strlen(name);

        int is_dir = 0;
        int is_reg = 0;
        int is_lnk = 0;
#ifdef DT_DIR
        if (ent->d_type == DT_DIR) {
            is_dir = 1;
        } else if (ent->d_type == DT_REG) {
            is_reg = 1;
        } else if (ent->d_type == DT_LNK) {
            is_lnk = 1;
        } else if (ent->d_type == DT_UNKNOWN)
#endif
        {
            struct stat lst;
            int lrc = -1;
            if (dfd >= 0) {
                lrc = fstatat(dfd, name, &lst, AT_SYMLINK_NOFOLLOW);
            } else {
                buf_clear(fullpath);
                buf_append(fullpath, cur_dir, cur_len);
                if (need_slash) buf_push(fullpath, '/');
                buf_append(fullpath, name, nlen);
                if (fullpath->oom) { closedir(dir); return 0; }
                lrc = lstat(fullpath->data, &lst);
            }
            if (lrc == 0) {
                if (S_ISDIR(lst.st_mode)) is_dir = 1;
                else if (S_ISREG(lst.st_mode)) is_reg = 1;
                else if (S_ISLNK(lst.st_mode)) is_lnk = 1;
            }
        }

        if (is_dir) {
            if (in_strvec(name, skip_dirs)) continue;
            buf_clear(fullpath);
            buf_append(fullpath, cur_dir, cur_len);
            if (need_slash) buf_push(fullpath, '/');
            buf_append(fullpath, name, nlen);
            if (fullpath->oom) { closedir(dir); return 0; }

            if (include_dirs) {
                struct stat dst;
                int have_dst = (dfd >= 0 ? fstatat(dfd, name, &dst, 0) : stat(fullpath->data, &dst)) == 0;
                scandir_emit_dir(dbuf, ri, fullpath->data, fullpath->len, cur_depth + 1, &dst, have_dst, include_mode);
            }
            if (max_depth < 0 || cur_depth < (int)max_depth) {
                if (*sp_ptr == *scap_ptr) {
                    size_t nc = *scap_ptr ? (*scap_ptr) * 2 : 64;
                    DirStackItem *ns = (DirStackItem *)realloc(*stack_ptr, nc * sizeof(DirStackItem));
                    if (!ns) { closedir(dir); return 0; }
                    *stack_ptr = ns;
                    *scap_ptr = nc;
                }
                (*stack_ptr)[*sp_ptr].path = br_strndup_safe(fullpath->data, fullpath->len);
                (*stack_ptr)[*sp_ptr].depth = cur_depth + 1;
                if (!(*stack_ptr)[*sp_ptr].path) { closedir(dir); return 0; }
                (*sp_ptr)++;
            }
        } else if (is_reg || (is_lnk && follow_file_symlinks)) {
            if (!has_any_suffix(name, nlen, suffixes)) continue;
            struct stat fst;
            int have_st = 0;
            if (is_lnk || stat_files) {
                int src_rc;
                if (dfd >= 0) {
                    src_rc = fstatat(dfd, name, &fst, 0);
                } else {
                    buf_clear(fullpath);
                    buf_append(fullpath, cur_dir, cur_len);
                    if (need_slash) buf_push(fullpath, '/');
                    buf_append(fullpath, name, nlen);
                    if (fullpath->oom) { closedir(dir); return 0; }
                    src_rc = stat(fullpath->data, &fst);
                }
                if (src_rc != 0 || !S_ISREG(fst.st_mode)) continue;
                have_st = 1;
            }
            buf_clear(fullpath);
            buf_append(fullpath, cur_dir, cur_len);
            if (need_slash) buf_push(fullpath, '/');
            buf_append(fullpath, name, nlen);
            if (fullpath->oom) { closedir(dir); return 0; }
            scandir_emit_file(fbuf, ri, fullpath->data, fullpath->len, &fst, have_st, is_lnk, include_mode);
        }
    }
    closedir(dir);
    return (!fbuf->oom && !dbuf->oom);
}

static void scandir_task_fn(size_t idx, void *vctx, SlrArena *arena) {
    (void)arena;
    ScandirCtx *ctx = (ScandirCtx *)vctx;
    ScandirTask *t = &ctx->tasks[idx];
    Buf fullpath;
    buf_init(&fullpath);
    DirStackItem *stack = (DirStackItem *)malloc(32 * sizeof(DirStackItem));
    size_t sp = 0, scap = stack ? 32 : 0;
    if (!stack) { t->oom = 1; return; }

    char *start_p = br_strdup_safe(t->path);
    if (!start_p) { free(stack); t->oom = 1; return; }
    stack[sp].path = start_p;
    stack[sp].depth = t->depth;
    sp++;

    while (sp > 0) {
        sp--;
        char *cur_dir = stack[sp].path;
        int cur_depth = stack[sp].depth;
        int ok = scandir_scan_one_dir(
            t->root_idx, cur_dir, cur_depth,
            ctx->suffixes, ctx->skip_dirs,
            ctx->max_depth, ctx->include_dirs, ctx->stat_files, ctx->follow_file_symlinks, ctx->include_mode,
            &t->fbuf, &t->dbuf, &fullpath,
            &stack, &sp, &scap
        );
        free(cur_dir);
        if (!ok) {
            t->oom = 1;
            break;
        }
    }
    while (sp > 0) free(stack[--sp].path);
    free(stack);
    buf_free(&fullpath);
}

BR_EXPORT int br_scandir_stat_batch(const char *req_json, char **out_json) {
    if (!req_json || !out_json) return -1;
    *out_json = NULL;

    const char *p = req_json;
    const char *end = req_json + strlen(req_json);
    p = js_skip_ws(p, end);
    if (p >= end || *p != '{') return -1;
    p = js_skip_ws(p + 1, end);

    StrVec roots, suffixes, skip_dirs;
    strvec_init(&roots);
    strvec_init(&suffixes);
    strvec_init(&skip_dirs);
    int64_t max_depth = -1;
    int include_dirs = 0;
    int stat_files = 1;
    int follow_file_symlinks = 1;
    int include_mode = 0;

    Buf kbuf;
    buf_init(&kbuf);
    if (p < end && *p != '}') {
        for (;;) {
            const char *k = NULL; size_t klen = 0;
            p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_STRICT);
            if (!p) goto parse_err;
            p = js_skip_ws(p, end);
            if (p >= end || *p != ':') goto parse_err;
            p = js_skip_ws(p + 1, end);
            if (js_key_eq(k, klen, "roots")) {
                p = js_parse_str_array(p, end, &roots, JS_UTF8_STRICT);
            } else if (js_key_eq(k, klen, "suffixes")) {
                p = js_parse_str_array(p, end, &suffixes, JS_UTF8_STRICT);
            } else if (js_key_eq(k, klen, "skip_dirs")) {
                p = js_parse_str_array(p, end, &skip_dirs, JS_UTF8_STRICT);
            } else if (js_key_eq(k, klen, "max_depth")) {
                p = js_parse_int_like(p, end, &max_depth, NULL, JS_UTF8_STRICT);
            } else if (js_key_eq(k, klen, "include_dirs")) {
                p = js_parse_truthy(p, end, &include_dirs, JS_UTF8_STRICT);
            } else if (js_key_eq(k, klen, "stat_files")) {
                p = js_parse_truthy(p, end, &stat_files, JS_UTF8_STRICT);
            } else if (js_key_eq(k, klen, "follow_file_symlinks")) {
                p = js_parse_truthy(p, end, &follow_file_symlinks, JS_UTF8_STRICT);
            } else if (js_key_eq(k, klen, "include_mode")) {
                p = js_parse_truthy(p, end, &include_mode, JS_UTF8_STRICT);
            } else {
                p = js_skip_value(p, end, 1);
            }
            if (!p) goto parse_err;
            p = js_skip_ws(p, end);
            if (p >= end) goto parse_err;
            if (*p == '}') { p++; break; }
            if (*p != ',') goto parse_err;
            p = js_skip_ws(p + 1, end);
        }
    }
    buf_free(&kbuf);

    Buf root_fbuf, root_dbuf, fullpath;
    buf_init(&root_fbuf);
    buf_init(&root_dbuf);
    buf_init(&fullpath);

    ScandirTask *tasks = NULL;
    size_t n_tasks = 0, cap_tasks = 0;

    /* Phase 1: Expand each root independently up to 2 levels until that root yields >= 16 subtrees,
     * so nested roots like .codex/sessions/2026/12/<day> fan out across all worker threads even when
     * sibling roots (e.g. ~/.claude/projects) already have many depth-1 subdirs! */
    for (size_t ri = 0; ri < roots.len; ri++) {
        const char *root = roots.items[ri];
        struct stat rst;
        if (stat(root, &rst) != 0 || !S_ISDIR(rst.st_mode)) continue;

        size_t rlen = strlen(root);
        while (rlen > 1 && root[rlen - 1] == '/') rlen--;

        DirStackItem *level = (DirStackItem *)malloc(sizeof(DirStackItem));
        if (!level) goto walk_oom;
        level[0].path = br_strndup_safe(root, rlen);
        level[0].depth = 0;
        if (!level[0].path) { free(level); goto walk_oom; }
        size_t n_level = 1;

        for (int pass = 0; pass < 3 && n_level > 0 && n_level < 16; pass++) {
            DirStackItem *next_lvl = NULL;
            size_t sp = 0, scap = 0;
            for (size_t li = 0; li < n_level; li++) {
                int ok = scandir_scan_one_dir(
                    ri, level[li].path, level[li].depth,
                    &suffixes, &skip_dirs, max_depth, include_dirs, stat_files, follow_file_symlinks, include_mode,
                    &root_fbuf, &root_dbuf, &fullpath,
                    &next_lvl, &sp, &scap
                );
                free(level[li].path);
                level[li].path = NULL;
                if (!ok) {
                    for (size_t k = li + 1; k < n_level; k++) free(level[k].path);
                    free(level);
                    while (sp > 0) free(next_lvl[--sp].path);
                    free(next_lvl);
                    goto walk_oom;
                }
            }
            free(level);
            level = next_lvl;
            n_level = sp;
        }

        for (size_t ci = 0; ci < n_level; ci++) {
            if (n_tasks == cap_tasks) {
                size_t nc = cap_tasks ? cap_tasks * 2 : 64;
                ScandirTask *nt = (ScandirTask *)realloc(tasks, nc * sizeof(ScandirTask));
                if (!nt) {
                    for (size_t k = ci; k < n_level; k++) free(level[k].path);
                    free(level);
                    goto walk_oom;
                }
                tasks = nt;
                cap_tasks = nc;
            }
            ScandirTask *t = &tasks[n_tasks++];
            memset(t, 0, sizeof(*t));
            t->root_idx = ri;
            t->path = level[ci].path;
            t->depth = level[ci].depth;
            buf_init(&t->fbuf);
            buf_init(&t->dbuf);
        }
        free(level);
    }

    /* Phase 2: Parallel subtree walk across up to 8 threads */
    if (n_tasks > 0) {
        ScandirCtx sdctx = {tasks, &suffixes, &skip_dirs, max_depth, include_dirs, stat_files, follow_file_symlinks, include_mode};
        run_parallel(n_tasks, n_tasks > 1 ? 8 : 1, scandir_task_fn, &sdctx);
    }

    /* Phase 3: Assemble JSON output */
    Buf out;
    buf_init(&out);
    buf_reserve(&out, root_fbuf.len + root_dbuf.len + n_tasks * 256 + 64);
    buf_append_cstr(&out, "{\"files\":[");
    int any_f = 0;
    if (root_fbuf.len > 0) {
        buf_append(&out, root_fbuf.data, root_fbuf.len);
        any_f = 1;
    }
    int any_oom = 0;
    for (size_t ti = 0; ti < n_tasks; ti++) {
        if (tasks[ti].oom) any_oom = 1;
        if (tasks[ti].fbuf.len > 0) {
            if (any_f) buf_push(&out, ',');
            buf_append(&out, tasks[ti].fbuf.data, tasks[ti].fbuf.len);
            any_f = 1;
        }
    }
    buf_append_cstr(&out, "],\"dirs\":[");
    int any_d = 0;
    if (root_dbuf.len > 0) {
        buf_append(&out, root_dbuf.data, root_dbuf.len);
        any_d = 1;
    }
    for (size_t ti = 0; ti < n_tasks; ti++) {
        if (tasks[ti].dbuf.len > 0) {
            if (any_d) buf_push(&out, ',');
            buf_append(&out, tasks[ti].dbuf.data, tasks[ti].dbuf.len);
            any_d = 1;
        }
        free(tasks[ti].path);
        buf_free(&tasks[ti].fbuf);
        buf_free(&tasks[ti].dbuf);
    }
    free(tasks);
    buf_append_cstr(&out, "]}");

    buf_free(&fullpath);
    buf_free(&root_fbuf);
    buf_free(&root_dbuf);
    strvec_free(&roots);
    strvec_free(&suffixes);
    strvec_free(&skip_dirs);

    if (any_oom || out.oom) {
        buf_free(&out);
        return -1;
    }
    *out_json = out.data;
    return 0;

walk_oom:
    for (size_t ti = 0; ti < n_tasks; ti++) {
        free(tasks[ti].path);
        buf_free(&tasks[ti].fbuf);
        buf_free(&tasks[ti].dbuf);
    }
    free(tasks);
    buf_free(&fullpath);
    buf_free(&root_fbuf);
    buf_free(&root_dbuf);
    strvec_free(&roots);
    strvec_free(&suffixes);
    strvec_free(&skip_dirs);
    return -1;

parse_err:
    buf_free(&kbuf);
    strvec_free(&roots);
    strvec_free(&suffixes);
    strvec_free(&skip_dirs);
    return -1;
}

/* =========================================================================
 * Kernel 1: br_scan_usage_files
 * 8-core chunked mmap/pread usage scanner for Codex, Claude, Antigravity, Pi.
 * ========================================================================= */

static inline int64_t bound_turn_ms(int64_t delta_ms) {
    if (delta_ms >= 250 && delta_ms <= 600000) return delta_ms;
    return 0;
}

static inline int is_ascii_ws(unsigned char c) {
    return c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\v' || c == '\f';
}

static void trim_ascii_ws(const char **ps, size_t *pn) {
    const char *s = *ps;
    size_t n = *pn;
    while (n > 0 && is_ascii_ws((unsigned char)*s)) { s++; n--; }
    while (n > 0 && is_ascii_ws((unsigned char)s[n - 1])) { n--; }
    *ps = s;
    *pn = n;
}

/* Exact Python 3 str.strip() Unicode whitespace set (all 29 Py_UNICODE_ISSPACE codepoints):
 * 0x09..0x0D, 0x1C..0x20, 0x85, 0xA0, 0x1680, 0x2000..0x200A, 0x2028, 0x2029, 0x202F, 0x205F, 0x3000 */
static inline size_t utf8_py_ws_head_len(const char *s, size_t n) {
    if (n == 0) return 0;
    unsigned char b0 = (unsigned char)s[0];
    if (b0 < 0x80) {
        return ((b0 >= 0x09 && b0 <= 0x0D) || (b0 >= 0x1C && b0 <= 0x20)) ? 1 : 0;
    }
    if (b0 == 0xC2 && n >= 2) {
        unsigned char b1 = (unsigned char)s[1];
        return (b1 == 0x85 || b1 == 0xA0) ? 2 : 0;
    }
    if (n >= 3) {
        unsigned char b1 = (unsigned char)s[1];
        unsigned char b2 = (unsigned char)s[2];
        if (b0 == 0xE1 && b1 == 0x9A && b2 == 0x80) return 3; /* U+1680 */
        if (b0 == 0xE2) {
            if (b1 == 0x80 && ((b2 >= 0x80 && b2 <= 0x8A) || b2 == 0xA8 || b2 == 0xA9 || b2 == 0xAF)) return 3;
            if (b1 == 0x81 && b2 == 0x9F) return 3; /* U+205F */
        }
        if (b0 == 0xE3 && b1 == 0x80 && b2 == 0x80) return 3; /* U+3000 */
    }
    return 0;
}

static inline size_t utf8_py_ws_tail_len(const char *s, size_t n) {
    if (n == 0) return 0;
    unsigned char last = (unsigned char)s[n - 1];
    if (last < 0x80) {
        return ((last >= 0x09 && last <= 0x0D) || (last >= 0x1C && last <= 0x20)) ? 1 : 0;
    }
    if (n >= 2 && (unsigned char)s[n - 2] == 0xC2) {
        if (last == 0x85 || last == 0xA0) return 2;
    }
    if (n >= 3) {
        unsigned char b0 = (unsigned char)s[n - 3];
        unsigned char b1 = (unsigned char)s[n - 2];
        if (b0 == 0xE1 && b1 == 0x9A && last == 0x80) return 3;
        if (b0 == 0xE2) {
            if (b1 == 0x80 && ((last >= 0x80 && last <= 0x8A) || last == 0xA8 || last == 0xA9 || last == 0xAF)) return 3;
            if (b1 == 0x81 && last == 0x9F) return 3;
        }
        if (b0 == 0xE3 && b1 == 0x80 && last == 0x80) return 3;
    }
    return 0;
}

static void trim_unicode_ws(const char **ps, size_t *pn) {
    const char *s = *ps;
    size_t n = *pn;
    size_t k;
    while ((k = utf8_py_ws_head_len(s, n)) > 0) { s += k; n -= k; }
    while ((k = utf8_py_ws_tail_len(s, n)) > 0) { n -= k; }
    *ps = s;
    *pn = n;
}

static int c_cwd_is_nonempty(const char *s, size_t n) {
    trim_unicode_ws(&s, &n);
    while (n > 0 && s[n - 1] == '/') n--;
    return n > 0;
}

/* Matches usage_stats._clean_title validity check (excluding scrub_sensitive_text which Python runs). */
static int c_is_valid_title_cand(const char *s, size_t n) {
    trim_unicode_ws(&s, &n);
    if (n == 0) return 0;
    /* Check <USER_REQUEST> ... </USER_REQUEST> */
    const char *open_tag = "<USER_REQUEST>";
    const char *close_tag = "</USER_REQUEST>";
    const char *u1 = (const char *)memmem(s, n, open_tag, 14);
    if (u1) {
        const char *inner_start = u1 + 14;
        size_t rem = (size_t)((s + n) - inner_start);
        const char *u2 = (const char *)memmem(inner_start, rem, close_tag, 15);
        if (u2) {
            s = inner_start;
            n = (size_t)(u2 - inner_start);
            trim_unicode_ws(&s, &n);
        }
    }
    /* Skip leading Unicode NBSP / IDEOGRAPHIC SPACE if any, and ASCII ws */
    while (n > 0) {
        unsigned char c = (unsigned char)s[0];
        if (is_ascii_ws(c)) { s++; n--; continue; }
        if (n >= 2 && c == 0xC2 && (unsigned char)s[1] == 0xA0) { s += 2; n -= 2; continue; }
        if (n >= 3 && c == 0xE3 && (unsigned char)s[1] == 0x80 && (unsigned char)s[2] == 0x80) { s += 3; n -= 3; continue; }
        break;
    }
    if (n == 0) return 0;
    if (n >= 20 && memcmp(s, "<environment_context", 20) == 0) return 0;
    if (n >= 12 && memcmp(s, "<permissions", 12) == 0) return 0;
    if (n >= 13 && memcmp(s, "<INSTRUCTIONS", 13) == 0) return 0;
    if (n >= 15 && memcmp(s, "<SYSTEM_MESSAGE", 15) == 0) return 0;
    return 1;
}

/* Single-pass fast prefilter for Codex usage lines matching usage_stats.py:794-804. */
static int codex_usage_line_prefilter(const char *line, size_t len) {
    const char *p = line;
    const char *end = line + len;
    while (p < end) {
        const char *q = (const char *)memchr(p, '"', (size_t)(end - p));
        if (!q) return 0;
        size_t rem = (size_t)(end - q);
        if (rem >= 11) {
            char c1 = q[1];
            switch (c1) {
                case 't':
                    if (rem >= 13 && memcmp(q, "\"token_count\"", 13) == 0) return 1;
                    if (rem >= 14 && memcmp(q, "\"turn_context\"", 14) == 0) return 1;
                    if (rem >= 15 && memcmp(q, "\"task_complete\"", 15) == 0) return 1;
                    if (rem >= 14 && memcmp(q, "\"turn_aborted\"", 14) == 0) return 1;
                    break;
                case 's':
                    if (rem >= 14 && memcmp(q, "\"session_meta\"", 14) == 0) return 1;
                    break;
                case 'r':
                    if (rem >= 11 && memcmp(q, "\"reasoning\"", 11) == 0) return 1;
                    break;
                case 'c':
                    if (rem >= 17 && memcmp(q, "\"custom_tool_call", 17) == 0) return 1;
                    break;
                case 'f':
                    if (rem >= 14 && memcmp(q, "\"function_call", 14) == 0) return 1;
                    break;
                case 'u':
                    if (rem >= 14 && memcmp(q, "\"user_message\"", 14) == 0) return 1;
                    break;
                default:
                    break;
            }
        }
        p = q + 1;
    }
    return 0;
}

/* Single-pass fast prefilter for Claude usage lines matching usage_stats.py:673-681. */
static void claude_usage_line_prefilter(
    const char *line,
    size_t len,
    int need_cwd,
    int *out_has_usage,
    int *out_has_anchor,
    int *out_has_cwd
) {
    int hu = 0, ha = 0, hc = 0;
    const char *p = line;
    const char *end = line + len;
    while (p < end) {
        const char *q = (const char *)memchr(p, '"', (size_t)(end - p));
        if (!q) break;
        size_t rem = (size_t)(end - q);
        char c1 = (rem > 1) ? q[1] : 0;
        if (!hu && c1 == 'u' && rem >= 7 && memcmp(q, "\"usage\"", 7) == 0) {
            hu = 1;
            break; /* has_usage already guarantees line passes prefilter & !was_cwd_only */
        } else if (need_cwd && !hc && c1 == 'c' && rem >= 5 && memcmp(q, "\"cwd\"", 5) == 0) {
            hc = 1;
        } else if (!ha) {
            if (c1 == 'a' && rem >= 13 && memcmp(q, "\"api-request\"", 13) == 0) ha = 1;
            else if (c1 == 's' && rem >= 13 && memcmp(q, "\"stop_reason\"", 13) == 0) ha = 1;
            else if (c1 == 't') {
                if (rem >= 13 && memcmp(q, "\"type\":\"user\"", 13) == 0) ha = 1;
                else if (rem >= 14 && memcmp(q, "\"type\": \"user\"", 14) == 0) ha = 1;
            }
        }
        p = q + 1;
    }
    *out_has_usage = hu;
    *out_has_anchor = ha;
    *out_has_cwd = hc;
}

/* Usage event row emitted by a file parser */
typedef struct {
    char   *dedup_key;
    int64_t ts_ms;
    char   *model;
    char   *session_id;
    int32_t cwd_idx; /* -1 = initial state workspace; >=0 = index into file's cwds */
    int64_t in_tok;
    int64_t out_tok;
    int64_t cr_tok;
    int64_t cw_tok;
    int64_t reas_tok;
    int64_t dur_ms;
    char   *provider;
    char   *source_kind;
    int     has_prov_cost;
    double  prov_cost;
} UsageRow;

typedef struct {
    int64_t dur_ms;
    char   *dedup_key;
} UsageBackfill;

typedef struct {
    UsageRow *items;
    size_t    len;
    size_t    cap;
} UsageRowVec;

static void urowvec_init(UsageRowVec *v) { v->items = NULL; v->len = 0; v->cap = 0; }
static void urowvec_free(UsageRowVec *v) {
    for (size_t i = 0; i < v->len; i++) {
        free(v->items[i].dedup_key);
        free(v->items[i].model);
        free(v->items[i].session_id);
        free(v->items[i].provider);
        free(v->items[i].source_kind);
    }
    free(v->items);
    v->items = NULL; v->len = 0; v->cap = 0;
}

static UsageRow *urowvec_push(UsageRowVec *v) {
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : 32;
        UsageRow *ni = (UsageRow *)realloc(v->items, nc * sizeof(UsageRow));
        if (!ni) return NULL;
        v->items = ni;
        v->cap = nc;
    }
    UsageRow *r = &v->items[v->len++];
    memset(r, 0, sizeof(*r));
    r->cwd_idx = -1;
    return r;
}

typedef struct {
    UsageBackfill *items;
    size_t         len;
    size_t         cap;
} BackfillVec;

static void bfvec_init(BackfillVec *v) { v->items = NULL; v->len = 0; v->cap = 0; }
static void bfvec_free(BackfillVec *v) {
    for (size_t i = 0; i < v->len; i++) free(v->items[i].dedup_key);
    free(v->items);
    v->items = NULL; v->len = 0; v->cap = 0;
}

static int bfvec_push(BackfillVec *v, int64_t dur_ms, const char *key) {
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : 8;
        UsageBackfill *ni = (UsageBackfill *)realloc(v->items, nc * sizeof(UsageBackfill));
        if (!ni) return 0;
        v->items = ni;
        v->cap = nc;
    }
    v->items[v->len].dur_ms = dur_ms;
    v->items[v->len].dedup_key = br_strdup_safe(key);
    if (!v->items[v->len].dedup_key) return 0;
    v->len++;
    return 1;
}

static int32_t cwd_table_intern(StrVec *cwds, const char *raw, size_t len) {
    for (size_t i = 0; i < cwds->len; i++) {
        if (strlen(cwds->items[i]) == len && memcmp(cwds->items[i], raw, len) == 0)
            return (int32_t)i;
    }
    if (!strvec_push(cwds, raw, len)) return -1;
    return (int32_t)(cwds->len - 1);
}

/* Codex micro-event emitted by each parallel slice */
typedef enum {
    CEV_SESSION_META = 1,
    CEV_TURN_CONTEXT = 2,
    CEV_PHASE        = 3,
    CEV_TITLE        = 4,
    CEV_TOKEN_COUNT  = 5
} CodexMicroKind;

typedef struct {
    CodexMicroKind kind;
    int64_t line_start;
    int64_t ts_ms;
    char   *s1; /* session_id or model or title or phase or rate_limits_raw */
    char   *s2; /* cwd */
    char   *s3; /* model (in session_meta) */
    int     phase_id; /* 0=none, 1=idle, 2=reasoning, 3=tool_use, 4=responding */
    int     is_running;
    int     anchor_op; /* 0=none, 1=set_if_ts, 2=reset_zero, 3=set_if_zero */
    int     has_info;
    int     has_lu;
    int64_t tt_all, tt_in, tt_cr, tt_cw, tt_out, tt_reas;
    int64_t lu_in, lu_cr, lu_cw, lu_out, lu_reas;
} CodexMicroEv;

typedef struct {
    CodexMicroEv *items;
    size_t        len;
    size_t        cap;
    int64_t       max_ts_ms;
    int           found_title;
} CodexSliceOut;

static void cslice_free(CodexSliceOut *o) {
    for (size_t i = 0; i < o->len; i++) {
        free(o->items[i].s1);
        free(o->items[i].s2);
        free(o->items[i].s3);
    }
    free(o->items);
    memset(o, 0, sizeof(*o));
}

static CodexMicroEv *cslice_push(CodexSliceOut *o) {
    if (o->len == o->cap) {
        size_t nc = o->cap ? o->cap * 2 : 64;
        CodexMicroEv *ni = (CodexMicroEv *)realloc(o->items, nc * sizeof(CodexMicroEv));
        if (!ni) return NULL;
        o->items = ni;
        o->cap = nc;
    }
    CodexMicroEv *ev = &o->items[o->len++];
    memset(ev, 0, sizeof(*ev));
    return ev;
}

/* Claude micro-event emitted by each parallel slice */
typedef enum {
    CLV_META_ONLY = 1,
    CLV_API_REQ   = 2,
    CLV_USER      = 3,
    CLV_USAGE     = 4
} ClaudeMicroKind;

typedef struct {
    ClaudeMicroKind kind;
    int64_t line_start;
    int64_t ts_ms;
    int     was_cwd_only;
    char   *cwd;
    char   *session_id;
    char   *title_cand;
    int     has_phase_update;
    int     phase_id; /* 1=idle, 3=tool_use, 4=responding */
    int     is_running;
    int     has_usage_row;
    char   *model;       /* msg.model */
    char   *req_model;   /* obj.requestedModel */
    char   *mid;
    char   *rid;
    int     is_sidechain;
    int64_t in_tok, out_tok, cr_tok, cw_tok, reas_tok;
} ClaudeMicroEv;

typedef struct {
    ClaudeMicroEv *items;
    size_t         len;
    size_t         cap;
    int            found_title;
    int            found_cwd;
} ClaudeSliceOut;

static void clslice_free(ClaudeSliceOut *o) {
    for (size_t i = 0; i < o->len; i++) {
        free(o->items[i].cwd);
        free(o->items[i].session_id);
        free(o->items[i].title_cand);
        free(o->items[i].model);
        free(o->items[i].req_model);
        free(o->items[i].mid);
        free(o->items[i].rid);
    }
    free(o->items);
    memset(o, 0, sizeof(*o));
}

static ClaudeMicroEv *clslice_push(ClaudeSliceOut *o) {
    if (o->len == o->cap) {
        size_t nc = o->cap ? o->cap * 2 : 64;
        ClaudeMicroEv *ni = (ClaudeMicroEv *)realloc(o->items, nc * sizeof(ClaudeMicroEv));
        if (!ni) return NULL;
        o->items = ni;
        o->cap = nc;
    }
    ClaudeMicroEv *ev = &o->items[o->len++];
    memset(ev, 0, sizeof(*ev));
    return ev;
}

static const char *phase_id_to_str(int pid, const char *fallback) {
    switch (pid) {
        case 1: return "idle";
        case 2: return "reasoning";
        case 3: return "tool_use";
        case 4: return "responding";
        default: return fallback;
    }
}

/* Parse Codex token usage dict (total_token_usage or last_token_usage). Sets *has_keys=1 if non-empty dict. */
static const char *parse_codex_tok_obj(
    const char *p, const char *end,
    int *has_keys,
    int64_t *tot, int64_t *in_t, int64_t *cr_t, int64_t *cw_t, int64_t *out_t, int64_t *reas_t,
    Buf *kbuf
) {
    *has_keys = 0;
    *tot = *in_t = *cr_t = *cw_t = *out_t = *reas_t = 0;
    p = js_skip_ws(p, end);
    if (p >= end || *p != '{') return js_skip_value(p, end, 1);
    p = js_skip_ws(p + 1, end);
    if (p < end && *p == '}') return p + 1;
    for (;;) {
        const char *k = NULL; size_t klen = 0;
        p = js_parse_key(p, end, &k, &klen, kbuf, JS_UTF8_IGNORE);
        if (!p) return NULL;
        *has_keys = 1;
        p = js_skip_ws(p, end);
        if (p >= end || *p != ':') return NULL;
        p = js_skip_ws(p + 1, end);
        int64_t val = 0;
        if (js_key_eq(k, klen, "total_tokens")) {
            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
            *tot = val > 0 ? val : 0;
        } else if (js_key_eq(k, klen, "input_tokens")) {
            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
            *in_t = val > 0 ? val : 0;
        } else if (js_key_eq(k, klen, "cached_input_tokens")) {
            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
            *cr_t = val > 0 ? val : 0;
        } else if (js_key_eq(k, klen, "cache_write_input_tokens")) {
            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
            *cw_t = val > 0 ? val : 0;
        } else if (js_key_eq(k, klen, "output_tokens")) {
            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
            *out_t = val > 0 ? val : 0;
        } else if (js_key_eq(k, klen, "reasoning_output_tokens")) {
            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
            *reas_t = val > 0 ? val : 0;
        } else {
            p = js_skip_value(p, end, 2);
        }
        if (!p) return NULL;
        p = js_skip_ws(p, end);
        if (p >= end) return NULL;
        if (*p == '}') return p + 1;
        if (*p != ',') return NULL;
        p = js_skip_ws(p + 1, end);
    }
}

/* Inspect Codex rate_limits dict: checks if primary or secondary is truthy, returns raw JSON slice. */
static const char *parse_codex_rate_limits(
    const char *p, const char *end,
    int *valid_rl,
    const char **raw_start, size_t *raw_len,
    Buf *kbuf
) {
    *valid_rl = 0;
    *raw_start = NULL;
    *raw_len = 0;
    p = js_skip_ws(p, end);
    if (p >= end || *p != '{') return js_skip_value(p, end, 1);
    const char *obj_start = p;
    p = js_skip_ws(p + 1, end);
    if (p < end && *p == '}') return p + 1;
    int has_ps = 0;
    for (;;) {
        const char *k = NULL; size_t klen = 0;
        p = js_parse_key(p, end, &k, &klen, kbuf, JS_UTF8_IGNORE);
        if (!p) return NULL;
        p = js_skip_ws(p, end);
        if (p >= end || *p != ':') return NULL;
        p = js_skip_ws(p + 1, end);
        if (js_key_eq(k, klen, "primary") || js_key_eq(k, klen, "secondary")) {
            int t = 0;
            p = js_parse_truthy(p, end, &t, JS_UTF8_IGNORE);
            if (t) has_ps = 1;
        } else {
            p = js_skip_value(p, end, 2);
        }
        if (!p) return NULL;
        p = js_skip_ws(p, end);
        if (p >= end) return NULL;
        if (*p == '}') {
            p++;
            if (has_ps) {
                *valid_rl = 1;
                *raw_start = obj_start;
                *raw_len = (size_t)(p - obj_start);
            }
            return p;
        }
        if (*p != ',') return NULL;
        p = js_skip_ws(p + 1, end);
    }
}

/* Parse Codex content list for first valid title candidate (used only when !has_title). */
static const char *parse_codex_msg_content_title(
    const char *p, const char *end,
    Buf *out_title, int *found_cand,
    Buf *kbuf, Buf *vbuf
) {
    *found_cand = 0;
    p = js_skip_ws(p, end);
    if (p >= end || *p != '[') return js_skip_value(p, end, 2);
    p = js_skip_ws(p + 1, end);
    if (p < end && *p == ']') return p + 1;
    for (;;) {
        p = js_skip_ws(p, end);
        if (*found_cand || p >= end || *p != '{') {
            p = js_skip_value(p, end, 2);
            if (!p) return NULL;
        } else {
            p = js_skip_ws(p + 1, end);
            int type_ok = 0;
            int has_txt = 0;
            Buf txt_tmp;
            buf_init(&txt_tmp);
            if (p < end && *p != '}') {
                for (;;) {
                    const char *k = NULL; size_t klen = 0;
                    p = js_parse_key(p, end, &k, &klen, kbuf, JS_UTF8_IGNORE);
                    if (!p) { buf_free(&txt_tmp); return NULL; }
                    p = js_skip_ws(p, end);
                    if (p >= end || *p != ':') { buf_free(&txt_tmp); return NULL; }
                    p = js_skip_ws(p + 1, end);
                    if (js_key_eq(k, klen, "type") && p < end && *p == '"') {
                        buf_clear(vbuf);
                        p = js_parse_string(p, end, vbuf, JS_UTF8_IGNORE);
                        if (!p) { buf_free(&txt_tmp); return NULL; }
                        if ((vbuf->len == 10 && memcmp(vbuf->data, "input_text", 10) == 0) ||
                            (vbuf->len == 4 && memcmp(vbuf->data, "text", 4) == 0)) {
                            type_ok = 1;
                        }
                    } else if (js_key_eq(k, klen, "text") && p < end && *p == '"') {
                        buf_clear(&txt_tmp);
                        p = js_parse_string(p, end, &txt_tmp, JS_UTF8_IGNORE);
                        if (!p) { buf_free(&txt_tmp); return NULL; }
                        has_txt = 1;
                    } else {
                        p = js_skip_value(p, end, 3);
                        if (!p) { buf_free(&txt_tmp); return NULL; }
                    }
                    p = js_skip_ws(p, end);
                    if (p >= end) { buf_free(&txt_tmp); return NULL; }
                    if (*p == '}') { p++; break; }
                    if (*p != ',') { buf_free(&txt_tmp); return NULL; }
                    p = js_skip_ws(p + 1, end);
                }
            } else if (p < end && *p == '}') {
                p++;
            } else {
                buf_free(&txt_tmp);
                return NULL;
            }
            if (type_ok && has_txt && c_is_valid_title_cand(txt_tmp.data ? txt_tmp.data : "", txt_tmp.len)) {
                buf_clear(out_title);
                buf_append(out_title, txt_tmp.data, txt_tmp.len);
                *found_cand = 1;
            }
            buf_free(&txt_tmp);
        }
        p = js_skip_ws(p, end);
        if (p >= end) return NULL;
        if (*p == ']') return p + 1;
        if (*p != ',') return NULL;
        p++;
    }
}

/* Scan a nominal byte range [slice_start, slice_end) of a Codex rollout JSONL file via streaming pread(). */
static void scan_codex_slice_fd(
    SlrArena *arena,
    int fd,
    size_t file_size,
    size_t slice_start,
    size_t slice_end,
    int is_first_slice,
    int initial_has_title,
    CodexSliceOut *out
) {
    memset(out, 0, sizeof(*out));
    out->found_title = initial_has_title;

    SliceLineReader slr;
    if (!slr_init(&slr, arena, fd, file_size, slice_start, slice_end, is_first_slice, 512 * 1024)) return;

    Buf kbuf, vbuf, etype, ptype, pl_id, pl_cwd, pl_model, pl_role, pl_msg, pl_txt, title_cand;
    buf_init(&kbuf); buf_init(&vbuf); buf_init(&etype); buf_init(&ptype);
    buf_init(&pl_id); buf_init(&pl_cwd); buf_init(&pl_model); buf_init(&pl_role);
    buf_init(&pl_msg); buf_init(&pl_txt); buf_init(&title_cand);

    const char *line = NULL;
    size_t line_len = 0, line_start = 0;
    while (slr_next_line(&slr, &line, &line_len, &line_start)) {
        if (line_len < 12) continue;
        if (!codex_usage_line_prefilter(line, line_len)) continue;

        /* Stream-parse top-level JSON object */
        const char *p = js_skip_ws(line, line + line_len);
        const char *end = line + line_len;
        if (p >= end || *p != '{') continue;
        p = js_skip_ws(p + 1, end);

        buf_clear(&etype); buf_clear(&ptype); buf_clear(&pl_id); buf_clear(&pl_cwd);
        buf_clear(&pl_model); buf_clear(&pl_role); buf_clear(&pl_msg); buf_clear(&pl_txt);
        buf_clear(&title_cand);
        int has_payload_dict = 0;
        int64_t ts_ms = 0;
        int has_rl = 0;
        const char *rl_start = NULL; size_t rl_len = 0;
        int has_info = 0, has_lu = 0, has_tt_keys = 0;
        int64_t tt_all = 0, tt_in = 0, tt_cr = 0, tt_cw = 0, tt_out = 0, tt_reas = 0;
        int64_t lu_in = 0, lu_cr = 0, lu_cw = 0, lu_out = 0, lu_reas = 0, lu_tot = 0;
        int found_content_title = 0;
        int valid = 1;

        if (p < end && *p != '}') {
            for (;;) {
                const char *k = NULL; size_t klen = 0;
                p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_IGNORE);
                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end || *p != ':') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);

                if (js_key_eq(k, klen, "type")) {
                    if (p < end && *p == '"') {
                        buf_clear(&etype);
                        p = js_parse_string(p, end, &etype, JS_UTF8_IGNORE);
                    } else {
                        p = js_skip_value(p, end, 1);
                    }
                } else if (js_key_eq(k, klen, "timestamp")) {
                    p = js_parse_ts_ms(p, end, &ts_ms, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "payload")) {
                    if (p < end && *p == '{') {
                        has_payload_dict = 1;
                        p = js_skip_ws(p + 1, end);
                        if (p < end && *p != '}') {
                            for (;;) {
                                const char *pk = NULL; size_t pklen = 0;
                                p = js_parse_key(p, end, &pk, &pklen, &kbuf, JS_UTF8_IGNORE);
                                if (!p) break;
                                p = js_skip_ws(p, end);
                                if (p >= end || *p != ':') { p = NULL; break; }
                                p = js_skip_ws(p + 1, end);

                                if (js_key_eq(pk, pklen, "type") && p < end && *p == '"') {
                                    buf_clear(&ptype);
                                    p = js_parse_string(p, end, &ptype, JS_UTF8_IGNORE);
                                } else if (js_key_eq(pk, pklen, "id") && p < end && *p == '"') {
                                    buf_clear(&pl_id);
                                    p = js_parse_string(p, end, &pl_id, JS_UTF8_IGNORE);
                                } else if (js_key_eq(pk, pklen, "cwd") && p < end && *p == '"') {
                                    buf_clear(&pl_cwd);
                                    p = js_parse_string(p, end, &pl_cwd, JS_UTF8_IGNORE);
                                } else if (js_key_eq(pk, pklen, "model") && p < end && *p == '"') {
                                    buf_clear(&pl_model);
                                    p = js_parse_string(p, end, &pl_model, JS_UTF8_IGNORE);
                                } else if (js_key_eq(pk, pklen, "role") && p < end && *p == '"') {
                                    buf_clear(&pl_role);
                                    p = js_parse_string(p, end, &pl_role, JS_UTF8_IGNORE);
                                } else if (!out->found_title && js_key_eq(pk, pklen, "message") && p < end && *p == '"') {
                                    buf_clear(&pl_msg);
                                    p = js_parse_string(p, end, &pl_msg, JS_UTF8_IGNORE);
                                } else if (!out->found_title && js_key_eq(pk, pklen, "text") && p < end && *p == '"') {
                                    buf_clear(&pl_txt);
                                    p = js_parse_string(p, end, &pl_txt, JS_UTF8_IGNORE);
                                } else if (!out->found_title && js_key_eq(pk, pklen, "content") && p < end && *p == '[') {
                                    p = parse_codex_msg_content_title(p, end, &title_cand, &found_content_title, &kbuf, &vbuf);
                                } else if (js_key_eq(pk, pklen, "rate_limits") && p < end && *p == '{') {
                                    p = parse_codex_rate_limits(p, end, &has_rl, &rl_start, &rl_len, &kbuf);
                                } else if (js_key_eq(pk, pklen, "info") && p < end && *p == '{') {
                                    has_info = 1;
                                    p = js_skip_ws(p + 1, end);
                                    if (p < end && *p != '}') {
                                        for (;;) {
                                            const char *ik = NULL; size_t iklen = 0;
                                            p = js_parse_key(p, end, &ik, &iklen, &kbuf, JS_UTF8_IGNORE);
                                            if (!p) break;
                                            p = js_skip_ws(p, end);
                                            if (p >= end || *p != ':') { p = NULL; break; }
                                            p = js_skip_ws(p + 1, end);
                                            if (js_key_eq(ik, iklen, "total_token_usage")) {
                                                p = parse_codex_tok_obj(p, end, &has_tt_keys, &tt_all, &tt_in, &tt_cr, &tt_cw, &tt_out, &tt_reas, &kbuf);
                                            } else if (js_key_eq(ik, iklen, "last_token_usage")) {
                                                p = parse_codex_tok_obj(p, end, &has_lu, &lu_tot, &lu_in, &lu_cr, &lu_cw, &lu_out, &lu_reas, &kbuf);
                                            } else {
                                                p = js_skip_value(p, end, 3);
                                            }
                                            if (!p) break;
                                            p = js_skip_ws(p, end);
                                            if (p >= end) { p = NULL; break; }
                                            if (*p == '}') { p++; break; }
                                            if (*p != ',') { p = NULL; break; }
                                            p = js_skip_ws(p + 1, end);
                                        }
                                    } else if (p < end && *p == '}') {
                                        p++;
                                    } else {
                                        p = NULL;
                                    }
                                } else {
                                    p = js_skip_value(p, end, 2);
                                }
                                if (!p) break;
                                p = js_skip_ws(p, end);
                                if (p >= end) { p = NULL; break; }
                                if (*p == '}') { p++; break; }
                                if (*p != ',') { p = NULL; break; }
                                p = js_skip_ws(p + 1, end);
                            }
                        } else if (p < end && *p == '}') {
                            p++;
                        } else {
                            p = NULL;
                        }
                    } else {
                        p = js_skip_value(p, end, 1);
                    }
                } else {
                    p = js_skip_value(p, end, 1);
                }

                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end) { valid = 0; break; }
                if (*p == '}') { p++; break; }
                if (*p != ',') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);
            }
        } else if (p < end && *p == '}') {
            p++;
        } else {
            valid = 0;
        }
        if (!valid) continue;
        p = js_skip_ws(p, end);
        if (p != end) continue;
        if (!has_payload_dict) continue;

        if (ts_ms > out->max_ts_ms) out->max_ts_ms = ts_ms;

        const char *et = etype.data ? etype.data : "";
        size_t etl = etype.len;
        const char *pt = ptype.data ? ptype.data : "";
        size_t ptl = ptype.len;

        if (etl == 12 && memcmp(et, "session_meta", 12) == 0) {
            CodexMicroEv *ev = cslice_push(out);
            if (!ev) break;
            ev->kind = CEV_SESSION_META;
            ev->ts_ms = ts_ms;
            if (pl_id.len > 0) {
                const char *s = pl_id.data; size_t n = pl_id.len;
                trim_ascii_ws(&s, &n);
                if (n > 0) ev->s1 = br_strndup_safe(s, n);
            }
            if (pl_cwd.len > 0) {
                const char *s = pl_cwd.data; size_t n = pl_cwd.len;
                trim_ascii_ws(&s, &n);
                if (n > 0) ev->s2 = br_strndup_safe(pl_cwd.data, pl_cwd.len);
            }
            if (pl_model.len > 0) {
                const char *s = pl_model.data; size_t n = pl_model.len;
                trim_ascii_ws(&s, &n);
                if (n > 0) ev->s3 = br_strndup_safe(s, n);
            }
            continue;
        }
        if (etl == 12 && memcmp(et, "turn_context", 12) == 0) {
            CodexMicroEv *ev = cslice_push(out);
            if (!ev) break;
            ev->kind = CEV_TURN_CONTEXT;
            ev->ts_ms = ts_ms;
            if (pl_model.len > 0) {
                const char *s = pl_model.data; size_t n = pl_model.len;
                trim_ascii_ws(&s, &n);
                if (n > 0) ev->s1 = br_strndup_safe(s, n);
            }
            if (pl_cwd.len > 0) {
                const char *s = pl_cwd.data; size_t n = pl_cwd.len;
                trim_ascii_ws(&s, &n);
                if (n > 0) ev->s2 = br_strndup_safe(pl_cwd.data, pl_cwd.len);
            }
            continue;
        }
        if (etl == 13 && memcmp(et, "response_item", 13) == 0) {
            if (ptl == 9 && memcmp(pt, "reasoning", 9) == 0) {
                CodexMicroEv *ev = cslice_push(out);
                if (!ev) break;
                ev->kind = CEV_PHASE; ev->ts_ms = ts_ms;
                ev->phase_id = 2; ev->is_running = 1; ev->anchor_op = 0;
            } else if ((ptl == 16 && memcmp(pt, "custom_tool_call", 16) == 0) ||
                       (ptl == 13 && memcmp(pt, "function_call", 13) == 0)) {
                CodexMicroEv *ev = cslice_push(out);
                if (!ev) break;
                ev->kind = CEV_PHASE; ev->ts_ms = ts_ms;
                ev->phase_id = 3; ev->is_running = 1; ev->anchor_op = 0;
            } else if ((ptl == 23 && memcmp(pt, "custom_tool_call_output", 23) == 0) ||
                       (ptl == 20 && memcmp(pt, "function_call_output", 20) == 0)) {
                CodexMicroEv *ev = cslice_push(out);
                if (!ev) break;
                ev->kind = CEV_PHASE; ev->ts_ms = ts_ms;
                ev->phase_id = 4; ev->is_running = 1; ev->anchor_op = 1;
            } else if (ptl == 7 && memcmp(pt, "message", 7) == 0 && !out->found_title &&
                       pl_role.len == 4 && memcmp(pl_role.data, "user", 4) == 0 && found_content_title) {
                CodexMicroEv *ev = cslice_push(out);
                if (!ev) break;
                ev->kind = CEV_TITLE;
                ev->s1 = br_strndup_safe(title_cand.data, title_cand.len);
                out->found_title = 1;
            }
            continue;
        }
        if (etl == 9 && memcmp(et, "event_msg", 9) == 0) {
            if (ptl == 12 && memcmp(pt, "user_message", 12) == 0) {
                CodexMicroEv *ev = cslice_push(out);
                if (!ev) break;
                ev->kind = CEV_PHASE; ev->ts_ms = ts_ms;
                ev->phase_id = 4; ev->is_running = 1; ev->anchor_op = 1;
                if (!out->found_title) {
                    const char *t_src = (pl_msg.len > 0) ? pl_msg.data : (pl_txt.len > 0 ? pl_txt.data : NULL);
                    size_t t_len = (pl_msg.len > 0) ? pl_msg.len : pl_txt.len;
                    if (t_src && c_is_valid_title_cand(t_src, t_len)) {
                        ev->s1 = br_strndup_safe(t_src, t_len);
                        out->found_title = 1;
                    }
                }
                continue;
            }
            if ((ptl == 13 && memcmp(pt, "task_complete", 13) == 0) ||
                (ptl == 12 && memcmp(pt, "turn_aborted", 12) == 0)) {
                CodexMicroEv *ev = cslice_push(out);
                if (!ev) break;
                ev->kind = CEV_PHASE; ev->ts_ms = ts_ms;
                ev->phase_id = 1; ev->is_running = 0; ev->anchor_op = 2;
                continue;
            }
            if (ptl == 11 && memcmp(pt, "token_count", 11) == 0) {
                CodexMicroEv *ev = cslice_push(out);
                if (!ev) break;
                ev->kind = CEV_TOKEN_COUNT;
                ev->line_start = (int64_t)line_start;
                ev->ts_ms = ts_ms;
                if (has_rl && rl_start && rl_len > 0) {
                    ev->s1 = br_strndup_safe(rl_start, rl_len);
                }
                ev->has_info = has_info;
                ev->has_lu = has_lu;
                ev->tt_all = tt_all; ev->tt_in = tt_in; ev->tt_cr = tt_cr;
                ev->tt_cw = tt_cw; ev->tt_out = tt_out; ev->tt_reas = tt_reas;
                ev->lu_in = lu_in; ev->lu_cr = lu_cr; ev->lu_cw = lu_cw;
                ev->lu_out = lu_out; ev->lu_reas = lu_reas;
            }
        }
    }

    buf_free(&kbuf); buf_free(&vbuf); buf_free(&etype); buf_free(&ptype);
    buf_free(&pl_id); buf_free(&pl_cwd); buf_free(&pl_model); buf_free(&pl_role);
    buf_free(&pl_msg); buf_free(&pl_txt); buf_free(&title_cand);
    slr_free(&slr);
}

/* Parse Claude content (str or list of {type:"text", text:...}) for first valid title candidate. */
static const char *parse_claude_msg_title(
    const char *p, const char *end,
    Buf *out_title, int *found_cand,
    Buf *kbuf, Buf *vbuf
) {
    *found_cand = 0;
    p = js_skip_ws(p, end);
    if (p >= end) return NULL;
    if (*p == '"') {
        buf_clear(vbuf);
        p = js_parse_string(p, end, vbuf, JS_UTF8_IGNORE);
        if (!p) return NULL;
        if (c_is_valid_title_cand(vbuf->data ? vbuf->data : "", vbuf->len)) {
            buf_clear(out_title);
            buf_append(out_title, vbuf->data, vbuf->len);
            *found_cand = 1;
        }
        return p;
    }
    if (*p == '[') {
        p = js_skip_ws(p + 1, end);
        if (p < end && *p == ']') return p + 1;
        for (;;) {
            p = js_skip_ws(p, end);
            if (*found_cand || p >= end || *p != '{') {
                p = js_skip_value(p, end, 3);
                if (!p) return NULL;
            } else {
                p = js_skip_ws(p + 1, end);
                int type_ok = 0, has_txt = 0;
                Buf txt_tmp;
                buf_init(&txt_tmp);
                if (p < end && *p != '}') {
                    for (;;) {
                        const char *k = NULL; size_t klen = 0;
                        p = js_parse_key(p, end, &k, &klen, kbuf, JS_UTF8_IGNORE);
                        if (!p) { buf_free(&txt_tmp); return NULL; }
                        p = js_skip_ws(p, end);
                        if (p >= end || *p != ':') { buf_free(&txt_tmp); return NULL; }
                        p = js_skip_ws(p + 1, end);
                        if (js_key_eq(k, klen, "type") && p < end && *p == '"') {
                            buf_clear(vbuf);
                            p = js_parse_string(p, end, vbuf, JS_UTF8_IGNORE);
                            if (!p) { buf_free(&txt_tmp); return NULL; }
                            if (vbuf->len == 4 && memcmp(vbuf->data, "text", 4) == 0) type_ok = 1;
                        } else if (js_key_eq(k, klen, "text") && p < end && *p == '"') {
                            buf_clear(&txt_tmp);
                            p = js_parse_string(p, end, &txt_tmp, JS_UTF8_IGNORE);
                            if (!p) { buf_free(&txt_tmp); return NULL; }
                            has_txt = 1;
                        } else {
                            p = js_skip_value(p, end, 4);
                            if (!p) { buf_free(&txt_tmp); return NULL; }
                        }
                        p = js_skip_ws(p, end);
                        if (p >= end) { buf_free(&txt_tmp); return NULL; }
                        if (*p == '}') { p++; break; }
                        if (*p != ',') { buf_free(&txt_tmp); return NULL; }
                        p = js_skip_ws(p + 1, end);
                    }
                } else if (p < end && *p == '}') {
                    p++;
                } else {
                    buf_free(&txt_tmp);
                    return NULL;
                }
                if (type_ok && has_txt && c_is_valid_title_cand(txt_tmp.data ? txt_tmp.data : "", txt_tmp.len)) {
                    buf_clear(out_title);
                    buf_append(out_title, txt_tmp.data, txt_tmp.len);
                    *found_cand = 1;
                }
                buf_free(&txt_tmp);
            }
            p = js_skip_ws(p, end);
            if (p >= end) return NULL;
            if (*p == ']') return p + 1;
            if (*p != ',') return NULL;
            p++;
        }
    }
    return js_skip_value(p, end, 2);
}

/* Scan a nominal byte range [slice_start, slice_end) of a Claude JSONL file via streaming pread(). */
static void scan_claude_slice_fd(
    SlrArena *arena,
    int fd,
    size_t file_size,
    size_t slice_start,
    size_t slice_end,
    int is_first_slice,
    int initial_has_title,
    int initial_has_cwd,
    ClaudeSliceOut *out
) {
    memset(out, 0, sizeof(*out));
    out->found_title = initial_has_title;
    out->found_cwd = initial_has_cwd;

    SliceLineReader slr;
    if (!slr_init(&slr, arena, fd, file_size, slice_start, slice_end, is_first_slice, 512 * 1024)) return;

    Buf kbuf, vbuf, etype, cwd, sid, req_model, req_id, req_ref, msg_model, msg_id, stop_reason, title_cand;
    buf_init(&kbuf); buf_init(&vbuf); buf_init(&etype); buf_init(&cwd);
    buf_init(&sid); buf_init(&req_model); buf_init(&req_id); buf_init(&req_ref);
    buf_init(&msg_model); buf_init(&msg_id); buf_init(&stop_reason); buf_init(&title_cand);

    const char *line = NULL;
    size_t line_len = 0, line_start = 0;
    while (slr_next_line(&slr, &line, &line_len, &line_start)) {
        if (line_len < 6) continue;

        int has_usage = 0, has_anchor = 0, has_cwd = 0;
        claude_usage_line_prefilter(line, line_len, !out->found_cwd, &has_usage, &has_anchor, &has_cwd);
        int need_cwd = (!out->found_cwd) && has_cwd;
        if (!has_usage && !has_anchor && !need_cwd) continue;

        const char *p = js_skip_ws(line, line + line_len);
        const char *end = line + line_len;
        if (p >= end || *p != '{') continue;
        p = js_skip_ws(p + 1, end);

        buf_clear(&etype); buf_clear(&cwd); buf_clear(&sid);
        buf_clear(&req_model); buf_clear(&req_id); buf_clear(&req_ref);
        buf_clear(&msg_model); buf_clear(&msg_id); buf_clear(&stop_reason); buf_clear(&title_cand);
        int64_t ts_ms = 0;
        int is_sidechain = 0;
        int has_msg_dict = 0;
        int has_usage_dict = 0;
        int found_title_here = 0;
        int64_t in_tok = 0, out_tok = 0, cr_tok = 0, cw_tok = 0, reas_tok = 0;
        int valid = 1;

        if (p < end && *p != '}') {
            for (;;) {
                const char *k = NULL; size_t klen = 0;
                p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_IGNORE);
                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end || *p != ':') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);

                if (js_key_eq(k, klen, "type") && p < end && *p == '"') {
                    buf_clear(&etype);
                    p = js_parse_string(p, end, &etype, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "cwd") && p < end && *p == '"') {
                    buf_clear(&cwd);
                    p = js_parse_string(p, end, &cwd, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "sessionId") && p < end && *p == '"') {
                    buf_clear(&sid);
                    p = js_parse_string(p, end, &sid, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "timestamp")) {
                    p = js_parse_ts_ms(p, end, &ts_ms, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "requestedModel") && p < end && *p == '"') {
                    buf_clear(&req_model);
                    p = js_parse_string(p, end, &req_model, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "requestId") && p < end && *p == '"') {
                    buf_clear(&req_id);
                    p = js_parse_string(p, end, &req_id, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "requestRef") && p < end && *p == '"') {
                    buf_clear(&req_ref);
                    p = js_parse_string(p, end, &req_ref, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "isSidechain")) {
                    p = js_parse_truthy(p, end, &is_sidechain, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "message") && p < end && *p == '{') {
                    has_msg_dict = 1;
                    p = js_skip_ws(p + 1, end);
                    if (p < end && *p != '}') {
                        for (;;) {
                            const char *mk = NULL; size_t mklen = 0;
                            p = js_parse_key(p, end, &mk, &mklen, &kbuf, JS_UTF8_IGNORE);
                            if (!p) break;
                            p = js_skip_ws(p, end);
                            if (p >= end || *p != ':') { p = NULL; break; }
                            p = js_skip_ws(p + 1, end);

                            if (!out->found_title && js_key_eq(mk, mklen, "content") &&
                                ((etype.len == 4 && memcmp(etype.data, "user", 4) == 0) ||
                                 (etype.len == 0 && memmem(line, line_len < 512 ? line_len : 512, "\"user\"", 6) != NULL))) {
                                p = parse_claude_msg_title(p, end, &title_cand, &found_title_here, &kbuf, &vbuf);
                            } else if (js_key_eq(mk, mklen, "stop_reason") && p < end && *p == '"') {
                                buf_clear(&stop_reason);
                                p = js_parse_string(p, end, &stop_reason, JS_UTF8_IGNORE);
                            } else if (js_key_eq(mk, mklen, "model") && p < end && *p == '"') {
                                buf_clear(&msg_model);
                                p = js_parse_string(p, end, &msg_model, JS_UTF8_IGNORE);
                            } else if (js_key_eq(mk, mklen, "id") && p < end && *p == '"') {
                                buf_clear(&msg_id);
                                p = js_parse_string(p, end, &msg_id, JS_UTF8_IGNORE);
                            } else if (js_key_eq(mk, mklen, "usage") && p < end && *p == '{') {
                                has_usage_dict = 1;
                                p = js_skip_ws(p + 1, end);
                                if (p < end && *p != '}') {
                                    for (;;) {
                                        const char *uk = NULL; size_t uklen = 0;
                                        p = js_parse_key(p, end, &uk, &uklen, &kbuf, JS_UTF8_IGNORE);
                                        if (!p) break;
                                        p = js_skip_ws(p, end);
                                        if (p >= end || *p != ':') { p = NULL; break; }
                                        p = js_skip_ws(p + 1, end);
                                        int64_t val = 0;
                                        if (js_key_eq(uk, uklen, "input_tokens")) {
                                            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
                                            in_tok = val > 0 ? val : 0;
                                        } else if (js_key_eq(uk, uklen, "output_tokens")) {
                                            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
                                            out_tok = val > 0 ? val : 0;
                                        } else if (js_key_eq(uk, uklen, "cache_read_input_tokens")) {
                                            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
                                            cr_tok = val > 0 ? val : 0;
                                        } else if (js_key_eq(uk, uklen, "cache_creation_input_tokens")) {
                                            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
                                            cw_tok = val > 0 ? val : 0;
                                        } else if (js_key_eq(uk, uklen, "output_tokens_details") && p < end && *p == '{') {
                                            p = js_skip_ws(p + 1, end);
                                            if (p < end && *p != '}') {
                                                for (;;) {
                                                    const char *dk = NULL; size_t dklen = 0;
                                                    p = js_parse_key(p, end, &dk, &dklen, &kbuf, JS_UTF8_IGNORE);
                                                    if (!p) break;
                                                    p = js_skip_ws(p, end);
                                                    if (p >= end || *p != ':') { p = NULL; break; }
                                                    p = js_skip_ws(p + 1, end);
                                                    if (js_key_eq(dk, dklen, "thinking_tokens")) {
                                                        p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
                                                        reas_tok = val > 0 ? val : 0;
                                                    } else {
                                                        p = js_skip_value(p, end, 4);
                                                    }
                                                    if (!p) break;
                                                    p = js_skip_ws(p, end);
                                                    if (p >= end) { p = NULL; break; }
                                                    if (*p == '}') { p++; break; }
                                                    if (*p != ',') { p = NULL; break; }
                                                    p = js_skip_ws(p + 1, end);
                                                }
                                            } else if (p < end && *p == '}') {
                                                p++;
                                            } else {
                                                p = NULL;
                                            }
                                        } else {
                                            p = js_skip_value(p, end, 3);
                                        }
                                        if (!p) break;
                                        p = js_skip_ws(p, end);
                                        if (p >= end) { p = NULL; break; }
                                        if (*p == '}') { p++; break; }
                                        if (*p != ',') { p = NULL; break; }
                                        p = js_skip_ws(p + 1, end);
                                    }
                                } else if (p < end && *p == '}') {
                                    p++;
                                } else {
                                    p = NULL;
                                }
                            } else {
                                p = js_skip_value(p, end, 2);
                            }
                            if (!p) break;
                            p = js_skip_ws(p, end);
                            if (p >= end) { p = NULL; break; }
                            if (*p == '}') { p++; break; }
                            if (*p != ',') { p = NULL; break; }
                            p = js_skip_ws(p + 1, end);
                        }
                    } else if (p < end && *p == '}') {
                        p++;
                    } else {
                        p = NULL;
                    }
                } else {
                    p = js_skip_value(p, end, 1);
                }

                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end) { valid = 0; break; }
                if (*p == '}') { p++; break; }
                if (*p != ',') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);
            }
        } else if (p < end && *p == '}') {
            p++;
        } else {
            valid = 0;
        }
        if (!valid) continue;
        p = js_skip_ws(p, end);
        if (p != end) continue;

        ClaudeMicroEv *ev = clslice_push(out);
        if (!ev) break;
        ev->line_start = (int64_t)line_start;
        ev->ts_ms = ts_ms;
        ev->was_cwd_only = (!has_usage && !has_anchor) ? 1 : 0;

        if (!out->found_cwd && cwd.len > 0) {
            const char *cs = cwd.data; size_t cn = cwd.len;
            trim_ascii_ws(&cs, &cn);
            if (cn > 0) {
                ev->cwd = br_strndup_safe(cwd.data, cwd.len);
                if (c_cwd_is_nonempty(cwd.data, cwd.len)) out->found_cwd = 1;
            }
        }
        if (sid.len > 0) {
            const char *ss = sid.data; size_t sn = sid.len;
            trim_ascii_ws(&ss, &sn);
            if (sn > 0) ev->session_id = br_strndup_safe(ss, sn);
        }

        const char *et = etype.data ? etype.data : "";
        size_t etl = etype.len;
        if (etl == 11 && memcmp(et, "api-request", 11) == 0) {
            ev->kind = CLV_API_REQ;
            continue;
        }
        if (etl == 4 && memcmp(et, "user", 4) == 0) {
            ev->kind = CLV_USER;
            if (!out->found_title && has_msg_dict && found_title_here) {
                ev->title_cand = br_strndup_safe(title_cand.data, title_cand.len);
                out->found_title = 1;
            }
            continue;
        }
        if (!has_usage || !has_msg_dict) {
            ev->kind = CLV_META_ONLY;
            continue;
        }

        ev->kind = CLV_USAGE;
        ev->has_phase_update = 1;
        /* stop_reason classification */
        const char *sr = stop_reason.data ? stop_reason.data : "";
        size_t srl = stop_reason.len;
        trim_ascii_ws(&sr, &srl);
        char sr_low[32];
        size_t srl_c = srl < 31 ? srl : 31;
        for (size_t i = 0; i < srl_c; i++) sr_low[i] = ascii_tolower((unsigned char)sr[i]);
        sr_low[srl_c] = '\0';
        if (strcmp(sr_low, "tool_use") == 0) {
            ev->phase_id = 3; ev->is_running = 1;
        } else if (strcmp(sr_low, "end_turn") == 0 || strcmp(sr_low, "stop_sequence") == 0 || strcmp(sr_low, "max_tokens") == 0) {
            ev->phase_id = 1; ev->is_running = 0;
        } else {
            ev->phase_id = 4; ev->is_running = 1;
        }

        if (has_usage_dict && (in_tok + out_tok + cr_tok + cw_tok) > 0) {
            ev->has_usage_row = 1;
            ev->in_tok = in_tok; ev->out_tok = out_tok;
            ev->cr_tok = cr_tok; ev->cw_tok = cw_tok; ev->reas_tok = reas_tok;
            ev->is_sidechain = is_sidechain;
            if (msg_model.len > 0) ev->model = br_strndup_safe(msg_model.data, msg_model.len);
            if (req_model.len > 0) ev->req_model = br_strndup_safe(req_model.data, req_model.len);
            if (msg_id.len > 0) {
                const char *s = msg_id.data; size_t n = msg_id.len;
                trim_ascii_ws(&s, &n);
                if (n > 0) ev->mid = br_strndup_safe(s, n);
            }
            const char *rs = (req_id.len > 0) ? req_id.data : (req_ref.len > 0 ? req_ref.data : NULL);
            size_t rn = (req_id.len > 0) ? req_id.len : req_ref.len;
            if (rs && rn > 0) {
                trim_ascii_ws(&rs, &rn);
                if (rn > 0) ev->rid = br_strndup_safe(rs, rn);
            }
        }
    }

    buf_free(&kbuf); buf_free(&vbuf); buf_free(&etype); buf_free(&cwd);
    buf_free(&sid); buf_free(&req_model); buf_free(&req_id); buf_free(&req_ref);
    buf_free(&msg_model); buf_free(&msg_id); buf_free(&stop_reason); buf_free(&title_cand);
    slr_free(&slr);
}

/* Antigravity Active Workspaces regex equivalent: Active Workspaces:\s*\n\s*-\s*(/[^\n\r]+)
 * Searches within first 4096 Unicode codepoints of content. */
static int find_ag_active_workspace(const char *s, size_t len, Buf *out) {
    /* Cap to first 4096 Unicode codepoints */
    size_t cap_bytes = 0, cps = 0;
    while (cap_bytes < len && cps < 4096) {
        unsigned char c = (unsigned char)s[cap_bytes];
        if (c < 0x80) cap_bytes += 1;
        else if ((c & 0xE0) == 0xC0) cap_bytes += 2;
        else if ((c & 0xF0) == 0xE0) cap_bytes += 3;
        else if ((c & 0xF8) == 0xF0) cap_bytes += 4;
        else cap_bytes += 1;
        if (cap_bytes > len) cap_bytes = len;
        cps++;
    }
    const char *p = s;
    const char *end = s + cap_bytes;
    while (p < end) {
        const char *m = (const char *)memmem(p, (size_t)(end - p), "Active Workspaces:", 18);
        if (!m) return 0;
        const char *q = m + 18;
        /* Match whitespace containing at least one newline, then '-' followed by optional whitespace and '/' */
        int saw_nl = 0;
        while (q < end && (*q == ' ' || *q == '\t' || *q == '\r' || *q == '\n' || *q == '\v' || *q == '\f')) {
            if (*q == '\n') saw_nl = 1;
            q++;
        }
        if (saw_nl && q < end && *q == '-') {
            q++;
            while (q < end && (*q == ' ' || *q == '\t' || *q == '\r' || *q == '\n' || *q == '\v' || *q == '\f')) q++;
            if (q < end && *q == '/') {
                const char *ws_start = q;
                while (q < end && *q != '\n' && *q != '\r') q++;
                const char *ts = ws_start;
                size_t tn = (size_t)(q - ws_start);
                trim_ascii_ws(&ts, &tn);
                if (tn > 0) {
                    buf_clear(out);
                    buf_append(out, ts, tn);
                    return 1;
                }
            }
        }
        p = m + 18;
    }
    return 0;
}

/* Parse Antigravity tool_calls list for first /code/<owner>/<repo> hint (first 4 items). */
static const char *parse_ag_tc_code_ws(
    const char *p, const char *end,
    int *has_tools,
    int need_ws,
    Buf *out_ws, int *found_ws,
    Buf *kbuf, Buf *vbuf
) {
    (void)vbuf;
    *has_tools = 0;
    *found_ws = 0;
    p = js_skip_ws(p, end);
    if (p >= end || *p != '[') {
        int tr = 0;
        const char *after = js_parse_truthy(p, end, &tr, JS_UTF8_IGNORE);
        *has_tools = tr;
        return after;
    }
    p = js_skip_ws(p + 1, end);
    if (p < end && *p == ']') return p + 1;
    *has_tools = 1;
    int idx = 0;
    for (;;) {
        p = js_skip_ws(p, end);
        if (!need_ws || *found_ws || idx >= 4 || p >= end || *p != '{') {
            p = js_skip_value(p, end, 2);
            if (!p) return NULL;
        } else {
            p = js_skip_ws(p + 1, end);
            if (p < end && *p != '}') {
                for (;;) {
                    const char *k = NULL; size_t klen = 0;
                    p = js_parse_key(p, end, &k, &klen, kbuf, JS_UTF8_IGNORE);
                    if (!p) return NULL;
                    p = js_skip_ws(p, end);
                    if (p >= end || *p != ':') return NULL;
                    p = js_skip_ws(p + 1, end);
                    if (!*found_ws && js_key_eq(k, klen, "args") && p < end && *p == '{') {
                        p = js_skip_ws(p + 1, end);
                        Buf p_val, dp_val, sp_val;
                        buf_init(&p_val); buf_init(&dp_val); buf_init(&sp_val);
                        if (p < end && *p != '}') {
                            for (;;) {
                                const char *ak = NULL; size_t aklen = 0;
                                p = js_parse_key(p, end, &ak, &aklen, kbuf, JS_UTF8_IGNORE);
                                if (!p) { buf_free(&p_val); buf_free(&dp_val); buf_free(&sp_val); return NULL; }
                                p = js_skip_ws(p, end);
                                if (p >= end || *p != ':') { buf_free(&p_val); buf_free(&dp_val); buf_free(&sp_val); return NULL; }
                                p = js_skip_ws(p + 1, end);
                                if (js_key_eq(ak, aklen, "Path") && p < end && *p == '"') {
                                    buf_clear(&p_val);
                                    p = js_parse_string(p, end, &p_val, JS_UTF8_IGNORE);
                                } else if (js_key_eq(ak, aklen, "DirectoryPath") && p < end && *p == '"') {
                                    buf_clear(&dp_val);
                                    p = js_parse_string(p, end, &dp_val, JS_UTF8_IGNORE);
                                } else if (js_key_eq(ak, aklen, "SearchPath") && p < end && *p == '"') {
                                    buf_clear(&sp_val);
                                    p = js_parse_string(p, end, &sp_val, JS_UTF8_IGNORE);
                                } else {
                                    p = js_skip_value(p, end, 4);
                                }
                                if (!p) { buf_free(&p_val); buf_free(&dp_val); buf_free(&sp_val); return NULL; }
                                p = js_skip_ws(p, end);
                                if (p >= end) { buf_free(&p_val); buf_free(&dp_val); buf_free(&sp_val); return NULL; }
                                if (*p == '}') { p++; break; }
                                if (*p != ',') { buf_free(&p_val); buf_free(&dp_val); buf_free(&sp_val); return NULL; }
                                p = js_skip_ws(p + 1, end);
                            }
                        } else if (p < end && *p == '}') {
                            p++;
                        } else {
                            buf_free(&p_val); buf_free(&dp_val); buf_free(&sp_val);
                            return NULL;
                        }
                        const char *raw_p = p_val.len > 0 ? p_val.data : (dp_val.len > 0 ? dp_val.data : (sp_val.len > 0 ? sp_val.data : NULL));
                        size_t raw_n = p_val.len > 0 ? p_val.len : (dp_val.len > 0 ? dp_val.len : sp_val.len);
                        if (raw_p && raw_n > 0) {
                            trim_ascii_ws(&raw_p, &raw_n);
                            while (raw_n > 0 && *raw_p == '"') { raw_p++; raw_n--; }
                            while (raw_n > 0 && raw_p[raw_n - 1] == '"') { raw_n--; }
                            const char *cm = (const char *)memmem(raw_p, raw_n, "/code/", 6);
                            if (cm) {
                                const char *after_code = cm + 6;
                                size_t rem = (size_t)((raw_p + raw_n) - after_code);
                                const char *s1 = (const char *)memchr(after_code, '/', rem);
                                if (s1) {
                                    const char *part1 = s1 + 1;
                                    size_t rem1 = (size_t)((raw_p + raw_n) - part1);
                                    const char *s2 = (const char *)memchr(part1, '/', rem1);
                                    size_t p1len = s2 ? (size_t)(s2 - part1) : rem1;
                                    if (p1len > 0) {
                                        buf_clear(out_ws);
                                        buf_append(out_ws, part1, p1len);
                                        *found_ws = 1;
                                    }
                                }
                            }
                        }
                        buf_free(&p_val); buf_free(&dp_val); buf_free(&sp_val);
                    } else {
                        p = js_skip_value(p, end, 3);
                    }
                    if (!p) return NULL;
                    p = js_skip_ws(p, end);
                    if (p >= end) return NULL;
                    if (*p == '}') { p++; break; }
                    if (*p != ',') return NULL;
                    p = js_skip_ws(p + 1, end);
                }
            } else if (p < end && *p == '}') {
                p++;
            } else {
                return NULL;
            }
        }
        idx++;
        p = js_skip_ws(p, end);
        if (p >= end) return NULL;
        if (*p == ']') return p + 1;
        if (*p != ',') return NULL;
        p++;
    }
}

/* Per-file manifest entry + parsed output */
typedef enum {
    UAGENT_UNKNOWN     = 0,
    UAGENT_CODEX       = 1,
    UAGENT_CLAUDE      = 2,
    UAGENT_ANTIGRAVITY = 3,
    UAGENT_PI          = 4
} UsageAgent;

typedef struct {
    UsageAgent agent;
    char   *agent_str;
    char   *path;
    char   *fkey;
    int64_t start_offset;
    int64_t mtime_ms; /* fallback if > 0; else computed from fstat */

    /* Input prev_state */
    char   *st_session_id;
    char   *st_workspace_id;
    char   *st_workspace_label;
    char   *st_last_model;
    char   *st_session_title;
    int64_t st_last_event_ts_ms;
    char   *st_last_phase;
    int     st_is_running_hint;
    int64_t st_turn_anchor_ms;
    char   *st_pending_dedup_key;
    int64_t st_pending_start_ms;
    int64_t st_prev_tot_in;
    int64_t st_prev_tot_cr;
    int64_t st_prev_tot_cw;
    int64_t st_prev_tot_out;
    int64_t st_prev_tot_reas;
    int64_t st_prev_tot_all;
    char   *st_rate_limit_json;

    /* Open FD + size for streaming pread() on Codex/Claude */
    int     fd;
    size_t  file_size;
    struct stat file_st;
    size_t  slice_offset_idx;
    size_t  num_slices;

    /* Output */
    int     fallback;
    int     io_error;
    int64_t end_offset;
    StrVec  cwds;
    int32_t out_cwd_idx;
    char   *out_raw_title;      /* non-NULL if title was newly discovered -> Python runs _clean_title */
    char   *out_raw_rl_json;    /* non-NULL if Codex rate_limits updated -> Python formats */
    int64_t out_rl_ts_ms;
    UsageRowVec rows;
    BackfillVec backfills;
} UsageFileJob;

typedef struct {
    size_t  file_idx;
    size_t  slice_idx; /* relative to file */
    size_t  start;
    size_t  end;
    int     is_chunked;
    CodexSliceOut  codex_out;
    ClaudeSliceOut claude_out;
} UsageWorkItem;

static void parse_antigravity_file(UsageFileJob *job) {
    MappedFile mf;
    if (map_file_ro(job->path, &mf) != 0) {
        job->io_error = 1;
        job->end_offset = job->start_offset;
        return;
    }
    int64_t mtime_ms = job->mtime_ms > 0 ? job->mtime_ms : (int64_t)(BR_STAT_MTIME_SEC_D(mf.st) * 1000.0);
    job->end_offset = (int64_t)mf.size;
    if ((size_t)job->start_offset >= mf.size) {
        job->end_offset = job->start_offset;
        unmap_file_ro(&mf);
        return;
    }

    int ws_bound = (job->st_workspace_id && strcmp(job->st_workspace_id, "unbound") != 0);
    int has_title = (job->st_session_title && job->st_session_title[0] != '\0');
    int32_t cur_cwd_idx = -1;
    int phase_id = 0; /* 0=keep initial, 1=idle, 3=tool_use, 4=responding */

    Buf kbuf, vbuf, stype_b, model_b, content_b, wp0_b, ws_cand_b, tc_ws_b, step_str_b;
    buf_init(&kbuf); buf_init(&vbuf); buf_init(&stype_b); buf_init(&model_b);
    buf_init(&content_b); buf_init(&wp0_b); buf_init(&ws_cand_b); buf_init(&tc_ws_b); buf_init(&step_str_b);

    size_t pos = (size_t)job->start_offset;
    while (pos < mf.size) {
        size_t line_start = pos;
        const char *nl = (const char *)memchr(mf.data + pos, '\n', mf.size - pos);
        size_t line_end = nl ? (size_t)((nl - mf.data) + 1) : mf.size;
        pos = line_end;

        const char *line = mf.data + line_start;
        size_t line_len = line_end - line_start;
        if (line_len < 4) continue;

        const char *p = js_skip_ws(line, line + line_len);
        const char *end = line + line_len;
        if (p >= end || *p != '{') continue;
        p = js_skip_ws(p + 1, end);

        buf_clear(&stype_b); buf_clear(&model_b); buf_clear(&content_b);
        buf_clear(&wp0_b); buf_clear(&tc_ws_b); buf_clear(&step_str_b);
        int64_t created_ms = 0, ts_fallback_ms = 0;
        int has_wp0 = 0, has_content_str = 0, has_tc_list = 0, has_tools = 0, found_tc_ws = 0;
        int has_step_idx = 0, has_tok = 0, has_created = 0;
        int64_t in_tok = 0, out_tok = 0, cr_tok = 0, cw_tok = 0, think_tok = 0, reas_tok = 0;
        int valid = 1;

        if (p < end && *p != '}') {
            for (;;) {
                const char *k = NULL; size_t klen = 0;
                p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_IGNORE);
                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end || *p != ':') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);

                if (js_key_eq(k, klen, "type") && p < end && *p == '"') {
                    buf_clear(&stype_b);
                    p = js_parse_string(p, end, &stype_b, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "created_at")) {
                    has_created = 1;
                    p = js_parse_ts_ms(p, end, &created_ms, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "timestamp")) {
                    p = js_parse_ts_ms(p, end, &ts_fallback_ms, JS_UTF8_IGNORE);
                } else if (!ws_bound && js_key_eq(k, klen, "workspacePaths") && p < end && *p == '[') {
                    const char *q = js_skip_ws(p + 1, end);
                    if (q < end && *q == '"') {
                        buf_clear(&wp0_b);
                        const char *after_s = js_parse_string(q, end, &wp0_b, JS_UTF8_IGNORE);
                        if (!after_s) { valid = 0; break; }
                        has_wp0 = 1;
                    }
                    p = js_skip_value(p, end, 1);
                } else if ((!ws_bound || !has_title) && js_key_eq(k, klen, "content") && p < end && *p == '"') {
                    has_content_str = 1;
                    /* Skip giant content strings with NEON unless USER_INPUT or contains Active Workspaces! */
                    const char *s0 = p;
                    const char *s1 = js_skip_string(p, end);
                    if (!s1) { valid = 0; break; }
                    int maybe_ui = (!has_title) && (
                        (stype_b.len == 10 && memcmp(stype_b.data, "USER_INPUT", 10) == 0) ||
                        (stype_b.len == 0 && memmem(line, line_len < 256 ? line_len : 256, "\"USER_INPUT\"", 12) != NULL));
                    int want_c = maybe_ui || (!ws_bound && memmem(s0, (size_t)(s1 - s0), "Active Workspaces", 17) != NULL);
                    if (want_c) {
                        buf_clear(&content_b);
                        p = js_parse_string(s0, end, &content_b, JS_UTF8_IGNORE);
                    } else {
                        p = s1;
                    }
                } else if (js_key_eq(k, klen, "tool_calls")) {
                    if (p < end && *p == '[') has_tc_list = 1;
                    p = parse_ag_tc_code_ws(p, end, &has_tools, !ws_bound, &tc_ws_b, &found_tc_ws, &kbuf, &vbuf);
                } else if (js_key_eq(k, klen, "model") && p < end && *p == '"') {
                    buf_clear(&model_b);
                    p = js_parse_string(p, end, &model_b, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "step_index")) {
                    if (p < end && *p != 'n') {
                        if (*p == '"') {
                            buf_clear(&step_str_b);
                            p = js_parse_string(p, end, &step_str_b, JS_UTF8_IGNORE);
                            has_step_idx = 1;
                        } else if (*p == '-' || (*p >= '0' && *p <= '9')) {
                            const char *ne = js_skip_number(p, end);
                            if (!ne) { valid = 0; break; }
                            buf_clear(&step_str_b);
                            buf_append(&step_str_b, p, (size_t)(ne - p));
                            has_step_idx = 1;
                            p = ne;
                        } else {
                            p = js_skip_value(p, end, 1);
                        }
                    } else {
                        p = js_skip_value(p, end, 1);
                    }
                } else if (js_key_eq(k, klen, "input_tokens")) {
                    has_tok = 1;
                    int64_t v = 0; p = js_parse_int_like(p, end, &v, NULL, JS_UTF8_IGNORE);
                    in_tok = v > 0 ? v : 0;
                } else if (js_key_eq(k, klen, "output_tokens")) {
                    has_tok = 1;
                    int64_t v = 0; p = js_parse_int_like(p, end, &v, NULL, JS_UTF8_IGNORE);
                    out_tok = v > 0 ? v : 0;
                } else if (js_key_eq(k, klen, "cache_read_tokens")) {
                    int64_t v = 0; p = js_parse_int_like(p, end, &v, NULL, JS_UTF8_IGNORE);
                    cr_tok = v > 0 ? v : 0;
                } else if (js_key_eq(k, klen, "cache_write_tokens")) {
                    int64_t v = 0; p = js_parse_int_like(p, end, &v, NULL, JS_UTF8_IGNORE);
                    cw_tok = v > 0 ? v : 0;
                } else if (js_key_eq(k, klen, "thinking_tokens")) {
                    int64_t v = 0; p = js_parse_int_like(p, end, &v, NULL, JS_UTF8_IGNORE);
                    think_tok = v > 0 ? v : 0;
                } else if (js_key_eq(k, klen, "reasoning_tokens")) {
                    int64_t v = 0; p = js_parse_int_like(p, end, &v, NULL, JS_UTF8_IGNORE);
                    reas_tok = v > 0 ? v : 0;
                } else {
                    p = js_skip_value(p, end, 1);
                }

                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end) { valid = 0; break; }
                if (*p == '}') { p++; break; }
                if (*p != ',') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);
            }
        } else if (p < end && *p == '}') {
            p++;
        } else {
            valid = 0;
        }
        if (!valid) continue;
        p = js_skip_ws(p, end);
        if (p != end) continue;
        (void)has_created;

        int64_t ts_ms = created_ms > 0 ? created_ms : ts_fallback_ms;
        if (ts_ms > job->st_last_event_ts_ms) job->st_last_event_ts_ms = ts_ms;

        const char *sr = stype_b.data ? stype_b.data : "";
        size_t srl = stype_b.len;
        int is_user_input = (srl == 10 && memcmp(sr, "USER_INPUT", 10) == 0);
        int is_planner    = (srl == 16 && memcmp(sr, "PLANNER_RESPONSE", 16) == 0);
        int is_gen_sys    = (srl == 7 && memcmp(sr, "GENERIC", 7) == 0) ||
                            (srl == 14 && memcmp(sr, "SYSTEM_MESSAGE", 14) == 0);

        /* Duration backfill check */
        if (job->st_pending_dedup_key && job->st_pending_dedup_key[0] != '\0' &&
            job->st_pending_start_ms > 0 && ts_ms > 0 && ts_ms >= job->st_pending_start_ms) {
            if (!is_user_input) {
                int64_t dur = bound_turn_ms(ts_ms - job->st_pending_start_ms);
                if (dur > 0) {
                    if (job->rows.len > 0 &&
                        strcmp(job->rows.items[job->rows.len - 1].dedup_key, job->st_pending_dedup_key) == 0) {
                        job->rows.items[job->rows.len - 1].dur_ms = dur;
                    } else {
                        bfvec_push(&job->backfills, dur, job->st_pending_dedup_key);
                    }
                }
            }
            free(job->st_pending_dedup_key);
            job->st_pending_dedup_key = br_strdup_safe("");
            job->st_pending_start_ms = 0;
        }

        /* Workspace inference (exact if/elif/elif precedence!) */
        if (!ws_bound) {
            if (has_wp0) {
                if (c_cwd_is_nonempty(wp0_b.data ? wp0_b.data : "", wp0_b.len)) {
                    cur_cwd_idx = cwd_table_intern(&job->cwds, wp0_b.data, wp0_b.len);
                    ws_bound = 1;
                }
            } else if (has_content_str) {
                if (content_b.len > 0 &&
                    find_ag_active_workspace(content_b.data, content_b.len, &ws_cand_b) &&
                    c_cwd_is_nonempty(ws_cand_b.data, ws_cand_b.len)) {
                    cur_cwd_idx = cwd_table_intern(&job->cwds, ws_cand_b.data, ws_cand_b.len);
                    ws_bound = 1;
                }
            } else if (has_tc_list && found_tc_ws) {
                if (c_cwd_is_nonempty(tc_ws_b.data, tc_ws_b.len)) {
                    cur_cwd_idx = cwd_table_intern(&job->cwds, tc_ws_b.data, tc_ws_b.len);
                    ws_bound = 1;
                }
            }
        }

        if (is_user_input) {
            if (!has_title && has_content_str && c_is_valid_title_cand(content_b.data ? content_b.data : "", content_b.len)) {
                free(job->out_raw_title);
                job->out_raw_title = br_strndup_safe(content_b.data, content_b.len);
                has_title = 1;
            }
            phase_id = 4;
            job->st_is_running_hint = 1;
        } else if (is_planner) {
            phase_id = has_tools ? 3 : 1;
            job->st_is_running_hint = has_tools ? 1 : 0;
        } else if (is_gen_sys) {
            phase_id = 3;
            job->st_is_running_hint = 1;
        }

        if (!has_tok) continue;
        if ((in_tok + out_tok + cr_tok + cw_tok) <= 0) continue;

        const char *rm = model_b.data ? model_b.data : "";
        size_t rml = model_b.len;
        trim_ascii_ws(&rm, &rml);
        if (rml > 0) {
            free(job->st_last_model);
            job->st_last_model = br_strndup_safe(rm, rml);
        }
        const char *eff_model = (rml > 0) ? job->st_last_model :
                                ((job->st_last_model && job->st_last_model[0]) ? job->st_last_model : "gemini-antigravity");

        int64_t eff_ts = ts_ms > 0 ? ts_ms : mtime_ms;
        char stype_low[64];
        size_t st_len = srl < 63 ? srl : 63;
        for (size_t i = 0; i < st_len; i++) stype_low[i] = ascii_tolower((unsigned char)sr[i]);
        stype_low[st_len] = '\0';
        const char *stype_eff = st_len > 0 ? stype_low : "step";

        char dkey[160];
        if (has_step_idx && step_str_b.len > 0) {
            snprintf(dkey, sizeof(dkey), "ag:%.*s:%s", (int)(step_str_b.len < 64 ? step_str_b.len : 64), step_str_b.data, stype_eff);
        } else {
            snprintf(dkey, sizeof(dkey), "ag:%lld:%s", (long long)line_start, stype_eff);
        }

        if (is_planner && has_tools) {
            free(job->st_pending_dedup_key);
            job->st_pending_dedup_key = br_strdup_safe(dkey);
            job->st_pending_start_ms = eff_ts;
        }

        UsageRow *row = urowvec_push(&job->rows);
        if (!row) break;
        row->dedup_key = br_strdup_safe(dkey);
        row->ts_ms = eff_ts;
        row->model = br_strdup_safe(eff_model);
        row->session_id = br_strdup_safe(job->st_session_id ? job->st_session_id : "");
        row->cwd_idx = cur_cwd_idx;
        row->in_tok = in_tok;
        row->out_tok = out_tok;
        row->cr_tok = cr_tok;
        row->cw_tok = cw_tok;
        row->reas_tok = think_tok > 0 ? think_tok : reas_tok;
        row->dur_ms = 0;
        row->provider = br_strdup_safe("google");
        row->source_kind = br_strdup_safe(stype_eff);
        row->has_prov_cost = 0;
    }

    if (phase_id > 0) {
        free(job->st_last_phase);
        job->st_last_phase = br_strdup_safe(phase_id_to_str(phase_id, "idle"));
    }
    job->out_cwd_idx = cur_cwd_idx;
    buf_free(&kbuf); buf_free(&vbuf); buf_free(&stype_b); buf_free(&model_b);
    buf_free(&content_b); buf_free(&wp0_b); buf_free(&ws_cand_b); buf_free(&tc_ws_b); buf_free(&step_str_b);
    unmap_file_ro(&mf);
}

static void parse_pi_file(UsageFileJob *job) {
    MappedFile mf;
    if (map_file_ro(job->path, &mf) != 0) {
        job->io_error = 1;
        job->end_offset = job->start_offset;
        return;
    }
    int64_t mtime_ms = job->mtime_ms > 0 ? job->mtime_ms : (int64_t)(BR_STAT_MTIME_SEC_D(mf.st) * 1000.0);
    job->end_offset = (int64_t)mf.size;
    if ((size_t)job->start_offset >= mf.size) {
        job->end_offset = job->start_offset;
        unmap_file_ro(&mf);
        return;
    }

    int ws_bound = (job->st_workspace_id && strcmp(job->st_workspace_id, "unbound") != 0);
    int has_title = (job->st_session_title && job->st_session_title[0] != '\0');
    int32_t cur_cwd_idx = -1;

    Buf kbuf, vbuf, etype, sid, cwd, id_b, role_b, stop_b, model_b, prov_b, title_cand;
    buf_init(&kbuf); buf_init(&vbuf); buf_init(&etype); buf_init(&sid); buf_init(&cwd);
    buf_init(&id_b); buf_init(&role_b); buf_init(&stop_b); buf_init(&model_b); buf_init(&prov_b); buf_init(&title_cand);

    size_t pos = (size_t)job->start_offset;
    while (pos < mf.size) {
        size_t line_start = pos;
        const char *nl = (const char *)memchr(mf.data + pos, '\n', mf.size - pos);
        size_t line_end = nl ? (size_t)((nl - mf.data) + 1) : mf.size;
        pos = line_end;

        const char *line = mf.data + line_start;
        size_t line_len = line_end - line_start;
        if (line_len < 6) continue;

        int has_usage = (memmem(line, line_len, "\"usage\"", 7) != NULL);
        int is_meta = (!ws_bound && memmem(line, line_len, "\"session\"", 9) != NULL) ||
                      (memmem(line, line_len, "\"toolResult\"", 12) != NULL) ||
                      (!has_title && memmem(line, line_len, "\"user\"", 6) != NULL);
        if (!has_usage && !is_meta) continue;

        const char *p = js_skip_ws(line, line + line_len);
        const char *end = line + line_len;
        if (p >= end || *p != '{') continue;
        p = js_skip_ws(p + 1, end);

        buf_clear(&etype); buf_clear(&sid); buf_clear(&cwd); buf_clear(&id_b);
        buf_clear(&role_b); buf_clear(&stop_b); buf_clear(&model_b); buf_clear(&prov_b); buf_clear(&title_cand);
        int64_t outer_ts = 0, msg_ts = 0;
        int has_msg = 0, has_u = 0, found_title_here = 0;
        int64_t in_tok = 0, out_tok = 0, cr_tok = 0, cw_tok = 0, reas_tok = 0;
        int total_from_prov = 0, has_cost_tot = 0;
        double cost_tot = 0.0;
        int valid = 1;

        if (p < end && *p != '}') {
            for (;;) {
                const char *k = NULL; size_t klen = 0;
                p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_IGNORE);
                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end || *p != ':') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);

                if (js_key_eq(k, klen, "type") && p < end && *p == '"') {
                    buf_clear(&etype);
                    p = js_parse_string(p, end, &etype, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "timestamp")) {
                    p = js_parse_ts_ms(p, end, &outer_ts, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "id")) {
                    if (p < end && *p == '"') {
                        buf_clear(&id_b);
                        p = js_parse_string(p, end, &id_b, JS_UTF8_IGNORE);
                    } else if (p < end && (*p == '-' || (*p >= '0' && *p <= '9'))) {
                        const char *ne = js_skip_number(p, end);
                        if (!ne) { valid = 0; break; }
                        buf_clear(&id_b);
                        buf_append(&id_b, p, (size_t)(ne - p));
                        p = ne;
                    } else {
                        p = js_skip_value(p, end, 1);
                    }
                } else if (js_key_eq(k, klen, "cwd") && p < end && *p == '"') {
                    buf_clear(&cwd);
                    p = js_parse_string(p, end, &cwd, JS_UTF8_IGNORE);
                } else if (js_key_eq(k, klen, "message") && p < end && *p == '{') {
                    has_msg = 1;
                    p = js_skip_ws(p + 1, end);
                    if (p < end && *p != '}') {
                        for (;;) {
                            const char *mk = NULL; size_t mklen = 0;
                            p = js_parse_key(p, end, &mk, &mklen, &kbuf, JS_UTF8_IGNORE);
                            if (!p) break;
                            p = js_skip_ws(p, end);
                            if (p >= end || *p != ':') { p = NULL; break; }
                            p = js_skip_ws(p + 1, end);

                            if (js_key_eq(mk, mklen, "role") && p < end && *p == '"') {
                                buf_clear(&role_b);
                                p = js_parse_string(p, end, &role_b, JS_UTF8_IGNORE);
                            } else if (!has_title && js_key_eq(mk, mklen, "content")) {
                                p = parse_claude_msg_title(p, end, &title_cand, &found_title_here, &kbuf, &vbuf);
                            } else if (js_key_eq(mk, mklen, "stopReason") && p < end && *p == '"') {
                                buf_clear(&stop_b);
                                p = js_parse_string(p, end, &stop_b, JS_UTF8_IGNORE);
                            } else if (js_key_eq(mk, mklen, "model") && p < end && *p == '"') {
                                buf_clear(&model_b);
                                p = js_parse_string(p, end, &model_b, JS_UTF8_IGNORE);
                            } else if (js_key_eq(mk, mklen, "provider") && p < end && *p == '"') {
                                buf_clear(&prov_b);
                                p = js_parse_string(p, end, &prov_b, JS_UTF8_IGNORE);
                            } else if (js_key_eq(mk, mklen, "timestamp")) {
                                p = js_parse_ts_ms(p, end, &msg_ts, JS_UTF8_IGNORE);
                            } else if (js_key_eq(mk, mklen, "usage") && p < end && *p == '{') {
                                has_u = 1;
                                p = js_skip_ws(p + 1, end);
                                if (p < end && *p != '}') {
                                    for (;;) {
                                        const char *uk = NULL; size_t uklen = 0;
                                        p = js_parse_key(p, end, &uk, &uklen, &kbuf, JS_UTF8_IGNORE);
                                        if (!p) break;
                                        p = js_skip_ws(p, end);
                                        if (p >= end || *p != ':') { p = NULL; break; }
                                        p = js_skip_ws(p + 1, end);
                                        int64_t val = 0;
                                        if (js_key_eq(uk, uklen, "input")) {
                                            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
                                            in_tok = val > 0 ? val : 0;
                                        } else if (js_key_eq(uk, uklen, "output")) {
                                            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
                                            out_tok = val > 0 ? val : 0;
                                        } else if (js_key_eq(uk, uklen, "cacheRead")) {
                                            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
                                            cr_tok = val > 0 ? val : 0;
                                        } else if (js_key_eq(uk, uklen, "cacheWrite")) {
                                            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
                                            cw_tok = val > 0 ? val : 0;
                                        } else if (js_key_eq(uk, uklen, "reasoning")) {
                                            p = js_parse_int_like(p, end, &val, NULL, JS_UTF8_IGNORE);
                                            reas_tok = val > 0 ? val : 0;
                                        } else if (js_key_eq(uk, uklen, "cost") && p < end && *p == '{') {
                                            p = js_skip_ws(p + 1, end);
                                            if (p < end && *p != '}') {
                                                for (;;) {
                                                    const char *ck = NULL; size_t cklen = 0;
                                                    p = js_parse_key(p, end, &ck, &cklen, &kbuf, JS_UTF8_IGNORE);
                                                    if (!p) break;
                                                    p = js_skip_ws(p, end);
                                                    if (p >= end || *p != ':') { p = NULL; break; }
                                                    p = js_skip_ws(p + 1, end);
                                                    if (js_key_eq(ck, cklen, "totalFromProvider")) {
                                                        p = js_parse_truthy(p, end, &total_from_prov, JS_UTF8_IGNORE);
                                                    } else if (js_key_eq(ck, cklen, "total")) {
                                                        p = js_parse_double_like(p, end, &cost_tot, &has_cost_tot, JS_UTF8_IGNORE);
                                                    } else {
                                                        p = js_skip_value(p, end, 4);
                                                    }
                                                    if (!p) break;
                                                    p = js_skip_ws(p, end);
                                                    if (p >= end) { p = NULL; break; }
                                                    if (*p == '}') { p++; break; }
                                                    if (*p != ',') { p = NULL; break; }
                                                    p = js_skip_ws(p + 1, end);
                                                }
                                            } else if (p < end && *p == '}') {
                                                p++;
                                            } else {
                                                p = NULL;
                                            }
                                        } else {
                                            p = js_skip_value(p, end, 3);
                                        }
                                        if (!p) break;
                                        p = js_skip_ws(p, end);
                                        if (p >= end) { p = NULL; break; }
                                        if (*p == '}') { p++; break; }
                                        if (*p != ',') { p = NULL; break; }
                                        p = js_skip_ws(p + 1, end);
                                    }
                                } else if (p < end && *p == '}') {
                                    p++;
                                } else {
                                    p = NULL;
                                }
                            } else {
                                p = js_skip_value(p, end, 2);
                            }
                            if (!p) break;
                            p = js_skip_ws(p, end);
                            if (p >= end) { p = NULL; break; }
                            if (*p == '}') { p++; break; }
                            if (*p != ',') { p = NULL; break; }
                            p = js_skip_ws(p + 1, end);
                        }
                    } else if (p < end && *p == '}') {
                        p++;
                    } else {
                        p = NULL;
                    }
                } else {
                    p = js_skip_value(p, end, 1);
                }

                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end) { valid = 0; break; }
                if (*p == '}') { p++; break; }
                if (*p != ',') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);
            }
        } else if (p < end && *p == '}') {
            p++;
        } else {
            valid = 0;
        }
        if (!valid) continue;
        p = js_skip_ws(p, end);
        if (p != end) continue;

        if (outer_ts > job->st_last_event_ts_ms) job->st_last_event_ts_ms = outer_ts;

        if (etype.len == 7 && memcmp(etype.data, "session", 7) == 0) {
            if (id_b.len > 0) {
                const char *s = id_b.data; size_t n = id_b.len;
                trim_ascii_ws(&s, &n);
                if (n > 0) {
                    Buf ns; buf_init(&ns);
                    buf_append(&ns, "pi:", 3);
                    buf_append(&ns, s, n);
                    free(job->st_session_id);
                    job->st_session_id = ns.data;
                }
            }
            if (cwd.len > 0) {
                const char *s = cwd.data; size_t n = cwd.len;
                trim_ascii_ws(&s, &n);
                if (n > 0) {
                    if (c_cwd_is_nonempty(cwd.data, cwd.len)) {
                        cur_cwd_idx = cwd_table_intern(&job->cwds, cwd.data, cwd.len);
                        ws_bound = 1;
                    } else {
                        cur_cwd_idx = -1;
                        ws_bound = 0;
                    }
                }
            }
            continue;
        }

        if (!has_msg) continue;
        if (role_b.len == 4 && memcmp(role_b.data, "user", 4) == 0) {
            if (!has_title && found_title_here) {
                free(job->out_raw_title);
                job->out_raw_title = br_strndup_safe(title_cand.data, title_cand.len);
                has_title = 1;
            }
            free(job->st_last_phase); job->st_last_phase = br_strdup_safe("responding");
            job->st_is_running_hint = 1;
        } else if (role_b.len == 10 && memcmp(role_b.data, "toolResult", 10) == 0) {
            free(job->st_last_phase); job->st_last_phase = br_strdup_safe("tool_use");
            job->st_is_running_hint = 1;
        }
        if (!has_usage) continue;

        char sr_low[32];
        size_t srl = stop_b.len < 31 ? stop_b.len : 31;
        for (size_t i = 0; i < srl; i++) sr_low[i] = ascii_tolower((unsigned char)stop_b.data[i]);
        sr_low[srl] = '\0';
        if (strcmp(sr_low, "stop") == 0 || strcmp(sr_low, "end_turn") == 0) {
            free(job->st_last_phase); job->st_last_phase = br_strdup_safe("idle");
            job->st_is_running_hint = 0;
        } else {
            free(job->st_last_phase); job->st_last_phase = br_strdup_safe("tool_use");
            job->st_is_running_hint = 1;
        }

        if (!has_u || (in_tok + out_tok + cr_tok + cw_tok) <= 0) continue;

        const char *m_src = model_b.len > 0 ? model_b.data : ((job->st_last_model && job->st_last_model[0]) ? job->st_last_model : "pi-unknown");
        size_t m_len = strlen(m_src);
        trim_ascii_ws(&m_src, &m_len);
        char *new_model = br_strndup_safe(m_src, m_len);
        free(job->st_last_model);
        job->st_last_model = new_model;

        const char *p_src = prov_b.len > 0 ? prov_b.data : "pi";
        size_t p_len = strlen(p_src);
        trim_ascii_ws(&p_src, &p_len);

        int64_t eff_ts = outer_ts > 0 ? outer_ts : (msg_ts > 0 ? msg_ts : mtime_ms);
        int64_t dur_ms = (outer_ts > 0 && msg_ts > 0 && outer_ts > msg_ts) ? bound_turn_ms(eff_ts - msg_ts) : 0;

        char dkey[160];
        if (id_b.len > 0) {
            snprintf(dkey, sizeof(dkey), "pi:%.*s", (int)(id_b.len < 140 ? id_b.len : 140), id_b.data);
        } else {
            snprintf(dkey, sizeof(dkey), "pi:%lld", (long long)line_start);
        }

        UsageRow *row = urowvec_push(&job->rows);
        if (!row) break;
        row->dedup_key = br_strdup_safe(dkey);
        row->ts_ms = eff_ts;
        row->model = br_strdup_safe(job->st_last_model);
        row->session_id = br_strdup_safe(job->st_session_id ? job->st_session_id : "");
        row->cwd_idx = cur_cwd_idx;
        row->in_tok = in_tok;
        row->out_tok = out_tok;
        row->cr_tok = cr_tok;
        row->cw_tok = cw_tok;
        row->reas_tok = reas_tok;
        row->dur_ms = dur_ms;
        row->provider = br_strndup_safe(p_src, p_len);
        row->source_kind = br_strdup_safe("message");
        if (total_from_prov && has_cost_tot && cost_tot > 0.0) {
            row->has_prov_cost = 1;
            row->prov_cost = cost_tot;
        }
    }

    job->out_cwd_idx = cur_cwd_idx;
    buf_free(&kbuf); buf_free(&vbuf); buf_free(&etype); buf_free(&sid); buf_free(&cwd);
    buf_free(&id_b); buf_free(&role_b); buf_free(&stop_b); buf_free(&model_b); buf_free(&prov_b); buf_free(&title_cand);
    unmap_file_ro(&mf);
}

/* Sequential reducer merging slices 0..num_slices-1 for a Codex file in exact byte-offset order. */
static void reduce_codex_slices(UsageFileJob *job, UsageWorkItem *slices, size_t n_slices) {
    int64_t mtime_ms = job->mtime_ms > 0 ? job->mtime_ms : (int64_t)(BR_STAT_MTIME_SEC_D(job->file_st) * 1000.0);
    int ws_bound = (job->st_workspace_id && strcmp(job->st_workspace_id, "unbound") != 0);
    int has_title = (job->st_session_title && job->st_session_title[0] != '\0');
    int32_t cur_cwd_idx = -1;

    for (size_t si = 0; si < n_slices; si++) {
        CodexSliceOut *so = &slices[si].codex_out;
        if (so->max_ts_ms > job->st_last_event_ts_ms) job->st_last_event_ts_ms = so->max_ts_ms;
        for (size_t ei = 0; ei < so->len; ei++) {
            CodexMicroEv *ev = &so->items[ei];
            if (ev->kind == CEV_SESSION_META) {
                if (ev->s1 && ev->s1[0]) {
                    Buf ns; buf_init(&ns);
                    buf_append(&ns, "codex:", 6);
                    buf_append_cstr(&ns, ev->s1);
                    free(job->st_session_id);
                    job->st_session_id = ns.data;
                }
                if (ev->s2 && ev->s2[0]) {
                    if (c_cwd_is_nonempty(ev->s2, strlen(ev->s2))) {
                        cur_cwd_idx = cwd_table_intern(&job->cwds, ev->s2, strlen(ev->s2));
                        ws_bound = 1;
                    } else {
                        cur_cwd_idx = -1;
                        ws_bound = 0;
                    }
                }
                if (ev->s3 && ev->s3[0]) {
                    free(job->st_last_model);
                    job->st_last_model = br_strdup_safe(ev->s3);
                }
            } else if (ev->kind == CEV_TURN_CONTEXT) {
                if (ev->s1 && ev->s1[0]) {
                    free(job->st_last_model);
                    job->st_last_model = br_strdup_safe(ev->s1);
                }
                if (!ws_bound && ev->s2 && ev->s2[0]) {
                    if (c_cwd_is_nonempty(ev->s2, strlen(ev->s2))) {
                        cur_cwd_idx = cwd_table_intern(&job->cwds, ev->s2, strlen(ev->s2));
                        ws_bound = 1;
                    }
                }
                if (ev->ts_ms > 0 && job->st_turn_anchor_ms == 0) {
                    job->st_turn_anchor_ms = ev->ts_ms;
                }
            } else if (ev->kind == CEV_TITLE) {
                if (!has_title && ev->s1 && ev->s1[0]) {
                    free(job->out_raw_title);
                    job->out_raw_title = br_strdup_safe(ev->s1);
                    has_title = 1;
                }
            } else if (ev->kind == CEV_PHASE) {
                if (!has_title && ev->s1 && ev->s1[0]) {
                    free(job->out_raw_title);
                    job->out_raw_title = br_strdup_safe(ev->s1);
                    has_title = 1;
                }
                if (ev->anchor_op == 1 && ev->ts_ms > 0) {
                    job->st_turn_anchor_ms = ev->ts_ms;
                } else if (ev->anchor_op == 2) {
                    job->st_turn_anchor_ms = 0;
                }
                if (ev->phase_id > 0) {
                    free(job->st_last_phase);
                    job->st_last_phase = br_strdup_safe(phase_id_to_str(ev->phase_id, "idle"));
                    job->st_is_running_hint = ev->is_running;
                }
            } else if (ev->kind == CEV_TOKEN_COUNT) {
                int64_t eff_ts = ev->ts_ms > 0 ? ev->ts_ms : mtime_ms;
                if (ev->s1 && ev->s1[0]) {
                    free(job->out_raw_rl_json);
                    job->out_raw_rl_json = br_strdup_safe(ev->s1);
                    job->out_rl_ts_ms = eff_ts;
                }
                if (!ev->has_info) continue;
                int64_t tot_all = ev->tt_all;
                if (tot_all > 0 && tot_all == job->st_prev_tot_all) continue;

                int64_t d_in_raw, d_cr, d_cw, d_out, d_reas;
                if (job->st_prev_tot_all > 0 && tot_all > job->st_prev_tot_all) {
                    d_in_raw = ev->tt_in > job->st_prev_tot_in ? (ev->tt_in - job->st_prev_tot_in) : 0;
                    d_cr     = ev->tt_cr > job->st_prev_tot_cr ? (ev->tt_cr - job->st_prev_tot_cr) : 0;
                    d_cw     = ev->tt_cw > job->st_prev_tot_cw ? (ev->tt_cw - job->st_prev_tot_cw) : 0;
                    d_out    = ev->tt_out > job->st_prev_tot_out ? (ev->tt_out - job->st_prev_tot_out) : 0;
                    d_reas   = ev->tt_reas > job->st_prev_tot_reas ? (ev->tt_reas - job->st_prev_tot_reas) : 0;
                } else if (ev->has_lu) {
                    d_in_raw = ev->lu_in;
                    d_cr     = ev->lu_cr;
                    d_cw     = ev->lu_cw;
                    d_out    = ev->lu_out;
                    d_reas   = ev->lu_reas;
                } else {
                    d_in_raw = ev->tt_in;
                    d_cr     = ev->tt_cr;
                    d_cw     = ev->tt_cw;
                    d_out    = ev->tt_out;
                    d_reas   = ev->tt_reas;
                }

                if (tot_all > 0) {
                    job->st_prev_tot_in   = ev->tt_in;
                    job->st_prev_tot_cr   = ev->tt_cr;
                    job->st_prev_tot_cw   = ev->tt_cw;
                    job->st_prev_tot_out  = ev->tt_out;
                    job->st_prev_tot_reas = ev->tt_reas;
                    job->st_prev_tot_all  = tot_all;
                }

                int64_t fresh_in;
                if (d_cw > 0 && d_in_raw >= (d_cr + d_cw)) {
                    fresh_in = d_in_raw - d_cr - d_cw;
                } else {
                    fresh_in = d_in_raw > d_cr ? (d_in_raw - d_cr) : 0;
                }
                if ((fresh_in + d_out + d_cr + d_cw) <= 0) continue;

                int64_t dur_ms = (job->st_turn_anchor_ms > 0) ? bound_turn_ms(eff_ts - job->st_turn_anchor_ms) : 0;
                job->st_turn_anchor_ms = eff_ts;

                char dkey[64];
                snprintf(dkey, sizeof(dkey), "codex:%lld", (long long)ev->line_start);
                UsageRow *row = urowvec_push(&job->rows);
                if (!row) break;
                row->dedup_key = br_strdup_safe(dkey);
                row->ts_ms = eff_ts;
                row->model = br_strdup_safe((job->st_last_model && job->st_last_model[0]) ? job->st_last_model : "gpt-5.3-codex");
                row->session_id = br_strdup_safe(job->st_session_id ? job->st_session_id : "");
                row->cwd_idx = cur_cwd_idx;
                row->in_tok = fresh_in;
                row->out_tok = d_out;
                row->cr_tok = d_cr;
                row->cw_tok = d_cw;
                row->reas_tok = d_reas;
                row->dur_ms = dur_ms;
                row->provider = br_strdup_safe("openai");
                row->source_kind = br_strdup_safe("token_count");
                row->has_prov_cost = 0;
            }
        }
    }
    job->out_cwd_idx = cur_cwd_idx;
}

/* Simple open-addressing string->index hash table for Claude dedup within a chunk */
typedef struct {
    int64_t *slots; /* -1 = empty; >=0 = index into UsageRowVec */
    size_t   cap;
} StrIdxMap;

static uint64_t fnv1a_cstr(const char *s) {
    uint64_t h = 1469598103934665603ULL;
    while (*s) {
        h ^= (unsigned char)*s++;
        h *= 1099511628211ULL;
    }
    return h;
}

static void stridxmap_init(StrIdxMap *m, size_t cap) {
    size_t c = 64;
    while (c < cap * 2) c *= 2;
    m->slots = (int64_t *)malloc(c * sizeof(int64_t));
    m->cap = m->slots ? c : 0;
    for (size_t i = 0; i < m->cap; i++) m->slots[i] = -1;
}

static void stridxmap_free(StrIdxMap *m) { free(m->slots); m->slots = NULL; m->cap = 0; }

static int64_t stridxmap_find(const StrIdxMap *m, const UsageRowVec *rows, const char *key) {
    if (!m->slots || m->cap == 0) return -1;
    uint64_t mask = (uint64_t)(m->cap - 1);
    size_t idx = (size_t)(fnv1a_cstr(key) & mask);
    while (m->slots[idx] >= 0) {
        int64_t ri = m->slots[idx];
        if (strcmp(rows->items[ri].dedup_key, key) == 0) return ri;
        idx = (idx + 1) & (size_t)mask;
    }
    return -1;
}

static void stridxmap_insert(StrIdxMap *m, const UsageRowVec *rows, const char *key, int64_t row_idx) {
    if (!m->slots) return;
    if ((size_t)row_idx * 2 >= m->cap) {
        size_t nc = m->cap * 2;
        int64_t *ns = (int64_t *)malloc(nc * sizeof(int64_t));
        if (!ns) return;
        for (size_t i = 0; i < nc; i++) ns[i] = -1;
        uint64_t nmask = (uint64_t)(nc - 1);
        for (size_t i = 0; i < m->cap; i++) {
            int64_t ri = m->slots[i];
            if (ri >= 0) {
                size_t ni = (size_t)(fnv1a_cstr(rows->items[ri].dedup_key) & nmask);
                while (ns[ni] >= 0) ni = (ni + 1) & (size_t)nmask;
                ns[ni] = ri;
            }
        }
        free(m->slots);
        m->slots = ns;
        m->cap = nc;
    }
    uint64_t mask = (uint64_t)(m->cap - 1);
    size_t idx = (size_t)(fnv1a_cstr(key) & mask);
    while (m->slots[idx] >= 0) idx = (idx + 1) & (size_t)mask;
    m->slots[idx] = row_idx;
}

/* Sequential reducer merging slices 0..num_slices-1 for a Claude file in exact byte-offset order. */
static void reduce_claude_slices(UsageFileJob *job, UsageWorkItem *slices, size_t n_slices) {
    int64_t mtime_ms = job->mtime_ms > 0 ? job->mtime_ms : (int64_t)(BR_STAT_MTIME_SEC_D(job->file_st) * 1000.0);
    int ws_bound = (job->st_workspace_id && strcmp(job->st_workspace_id, "unbound") != 0);
    int has_title = (job->st_session_title && job->st_session_title[0] != '\0');
    int32_t cur_cwd_idx = -1;

    size_t est_rows = 0;
    for (size_t si = 0; si < n_slices; si++) est_rows += slices[si].claude_out.len;
    StrIdxMap dedup;
    stridxmap_init(&dedup, est_rows < 64 ? 64 : est_rows);

    for (size_t si = 0; si < n_slices; si++) {
        ClaudeSliceOut *so = &slices[si].claude_out;
        for (size_t ei = 0; ei < so->len; ei++) {
            ClaudeMicroEv *ev = &so->items[ei];
            if (ws_bound && ev->was_cwd_only) continue;

            if (!ws_bound && ev->cwd && ev->cwd[0]) {
                if (c_cwd_is_nonempty(ev->cwd, strlen(ev->cwd))) {
                    cur_cwd_idx = cwd_table_intern(&job->cwds, ev->cwd, strlen(ev->cwd));
                    ws_bound = 1;
                }
            }
            if (ev->session_id && ev->session_id[0]) {
                Buf ns; buf_init(&ns);
                buf_append(&ns, "claude:", 7);
                buf_append_cstr(&ns, ev->session_id);
                free(job->st_session_id);
                job->st_session_id = ns.data;
            }
            if (ev->ts_ms > job->st_last_event_ts_ms) job->st_last_event_ts_ms = ev->ts_ms;

            if (ev->kind == CLV_API_REQ) {
                if (ev->ts_ms > 0) job->st_turn_anchor_ms = ev->ts_ms;
                free(job->st_last_phase); job->st_last_phase = br_strdup_safe("responding");
                job->st_is_running_hint = 1;
                continue;
            }
            if (ev->kind == CLV_USER) {
                if (ev->ts_ms > 0) job->st_turn_anchor_ms = ev->ts_ms;
                if (!has_title && ev->title_cand && ev->title_cand[0]) {
                    free(job->out_raw_title);
                    job->out_raw_title = br_strdup_safe(ev->title_cand);
                    has_title = 1;
                }
                free(job->st_last_phase); job->st_last_phase = br_strdup_safe("tool_use");
                job->st_is_running_hint = 1;
                continue;
            }
            if (ev->kind != CLV_USAGE) continue;

            if (ev->has_phase_update) {
                free(job->st_last_phase);
                job->st_last_phase = br_strdup_safe(phase_id_to_str(ev->phase_id, "responding"));
                job->st_is_running_hint = ev->is_running;
            }
            if (!ev->has_usage_row) continue;

            const char *m_pick = (ev->model && ev->model[0]) ? ev->model :
                                 ((ev->req_model && ev->req_model[0]) ? ev->req_model :
                                  ((job->st_last_model && job->st_last_model[0]) ? job->st_last_model : "claude-unknown"));
            size_t m_len = strlen(m_pick);
            trim_ascii_ws(&m_pick, &m_len);
            if (m_len > 0 && m_pick[0] == '<') continue;
            if (m_len == 9 && memcmp(m_pick, "synthetic", 9) == 0) continue;

            char *new_model = br_strndup_safe(m_pick, m_len);
            free(job->st_last_model);
            job->st_last_model = new_model;

            int64_t eff_ts = ev->ts_ms > 0 ? ev->ts_ms : mtime_ms;
            int64_t dur_ms = (job->st_turn_anchor_ms > 0) ? bound_turn_ms(eff_ts - job->st_turn_anchor_ms) : 0;

            Buf dk; buf_init(&dk);
            if ((ev->mid && ev->mid[0]) || (ev->rid && ev->rid[0])) {
                if (ev->mid) buf_append_cstr(&dk, ev->mid);
                buf_push(&dk, ':');
                if (ev->rid) buf_append_cstr(&dk, ev->rid);
            } else {
                buf_append(&dk, "line:", 5);
                buf_append_i64(&dk, ev->line_start);
            }

            int64_t existing_i = stridxmap_find(&dedup, &job->rows, dk.data);
            if (existing_i >= 0) {
                UsageRow *pr = &job->rows.items[existing_i];
                pr->ts_ms = eff_ts;
                free(pr->model); pr->model = br_strdup_safe(job->st_last_model);
                free(pr->session_id); pr->session_id = br_strdup_safe(job->st_session_id ? job->st_session_id : "");
                pr->cwd_idx = cur_cwd_idx;
                if (ev->in_tok > pr->in_tok) pr->in_tok = ev->in_tok;
                if (ev->out_tok > pr->out_tok) pr->out_tok = ev->out_tok;
                if (ev->cr_tok > pr->cr_tok) pr->cr_tok = ev->cr_tok;
                if (ev->cw_tok > pr->cw_tok) pr->cw_tok = ev->cw_tok;
                if (ev->reas_tok > pr->reas_tok) pr->reas_tok = ev->reas_tok;
                if (dur_ms > pr->dur_ms) pr->dur_ms = dur_ms;
                free(pr->source_kind);
                pr->source_kind = br_strdup_safe(ev->is_sidechain ? "sidechain" : "assistant");
                buf_free(&dk);
            } else {
                int64_t new_idx = (int64_t)job->rows.len;
                UsageRow *row = urowvec_push(&job->rows);
                if (!row) { buf_free(&dk); break; }
                row->dedup_key = dk.data; /* transfers ownership */
                row->ts_ms = eff_ts;
                row->model = br_strdup_safe(job->st_last_model);
                row->session_id = br_strdup_safe(job->st_session_id ? job->st_session_id : "");
                row->cwd_idx = cur_cwd_idx;
                row->in_tok = ev->in_tok;
                row->out_tok = ev->out_tok;
                row->cr_tok = ev->cr_tok;
                row->cw_tok = ev->cw_tok;
                row->reas_tok = ev->reas_tok;
                row->dur_ms = dur_ms;
                row->provider = br_strdup_safe("anthropic");
                row->source_kind = br_strdup_safe(ev->is_sidechain ? "sidechain" : "assistant");
                row->has_prov_cost = 0;
                stridxmap_insert(&dedup, &job->rows, row->dedup_key, new_idx);
            }
        }
    }
    job->out_cwd_idx = cur_cwd_idx;
    stridxmap_free(&dedup);
}

typedef struct {
    UsageFileJob  *jobs;
    UsageWorkItem *items;
    size_t        *order;
} UsageExecCtx;

static void usage_work_fn(size_t task_idx, void *vctx, SlrArena *arena) {
    UsageExecCtx *ctx = (UsageExecCtx *)vctx;
    UsageWorkItem *wi = &ctx->items[ctx->order ? ctx->order[task_idx] : task_idx];
    UsageFileJob *job = &ctx->jobs[wi->file_idx];

    if (job->agent == UAGENT_CODEX) {
        int has_title = (job->st_session_title && job->st_session_title[0] != '\0');
        scan_codex_slice_fd(arena, job->fd, job->file_size, wi->start, wi->end, wi->slice_idx == 0, has_title, &wi->codex_out);
    } else if (job->agent == UAGENT_CLAUDE) {
        int has_title = (job->st_session_title && job->st_session_title[0] != '\0');
        int has_cwd = (job->st_workspace_id && strcmp(job->st_workspace_id, "unbound") != 0);
        scan_claude_slice_fd(arena, job->fd, job->file_size, wi->start, wi->end, wi->slice_idx == 0, has_title, has_cwd, &wi->claude_out);
    } else if (job->agent == UAGENT_ANTIGRAVITY) {
        parse_antigravity_file(job);
    } else if (job->agent == UAGENT_PI) {
        parse_pi_file(job);
    }
}

static void usage_job_free(UsageFileJob *j) {
    free(j->agent_str); free(j->path); free(j->fkey);
    free(j->st_session_id); free(j->st_workspace_id); free(j->st_workspace_label);
    free(j->st_last_model); free(j->st_session_title); free(j->st_last_phase);
    free(j->st_pending_dedup_key); free(j->st_rate_limit_json);
    free(j->out_raw_title); free(j->out_raw_rl_json);
    if (j->fd >= 0) { close(j->fd); j->fd = -1; }
    strvec_free(&j->cwds);
    urowvec_free(&j->rows);
    bfvec_free(&j->backfills);
}

static const char *parse_usage_state_obj(const char *p, const char *end, UsageFileJob *j, Buf *kbuf, Buf *vbuf) {
    p = js_skip_ws(p, end);
    if (p >= end || *p != '{') return js_skip_value(p, end, 2);
    p = js_skip_ws(p + 1, end);
    if (p < end && *p == '}') return p + 1;
    for (;;) {
        const char *k = NULL; size_t klen = 0;
        p = js_parse_key(p, end, &k, &klen, kbuf, JS_UTF8_STRICT);
        if (!p) return NULL;
        p = js_skip_ws(p, end);
        if (p >= end || *p != ':') return NULL;
        p = js_skip_ws(p + 1, end);

        if (js_key_eq(k, klen, "session_id") && p < end && *p == '"') {
            buf_clear(vbuf); p = js_parse_string(p, end, vbuf, JS_UTF8_STRICT);
            if (p) { free(j->st_session_id); j->st_session_id = br_strndup_safe(vbuf->data, vbuf->len); }
        } else if (js_key_eq(k, klen, "workspace_id") && p < end && *p == '"') {
            buf_clear(vbuf); p = js_parse_string(p, end, vbuf, JS_UTF8_STRICT);
            if (p) { free(j->st_workspace_id); j->st_workspace_id = br_strndup_safe(vbuf->data, vbuf->len); }
        } else if (js_key_eq(k, klen, "workspace_label") && p < end && *p == '"') {
            buf_clear(vbuf); p = js_parse_string(p, end, vbuf, JS_UTF8_STRICT);
            if (p) { free(j->st_workspace_label); j->st_workspace_label = br_strndup_safe(vbuf->data, vbuf->len); }
        } else if (js_key_eq(k, klen, "last_model") && p < end && *p == '"') {
            buf_clear(vbuf); p = js_parse_string(p, end, vbuf, JS_UTF8_STRICT);
            if (p) { free(j->st_last_model); j->st_last_model = br_strndup_safe(vbuf->data, vbuf->len); }
        } else if (js_key_eq(k, klen, "session_title") && p < end && *p == '"') {
            buf_clear(vbuf); p = js_parse_string(p, end, vbuf, JS_UTF8_STRICT);
            if (p) { free(j->st_session_title); j->st_session_title = br_strndup_safe(vbuf->data, vbuf->len); }
        } else if (js_key_eq(k, klen, "last_phase") && p < end && *p == '"') {
            buf_clear(vbuf); p = js_parse_string(p, end, vbuf, JS_UTF8_STRICT);
            if (p) { free(j->st_last_phase); j->st_last_phase = br_strndup_safe(vbuf->data, vbuf->len); }
        } else if (js_key_eq(k, klen, "pending_dedup_key") && p < end && *p == '"') {
            buf_clear(vbuf); p = js_parse_string(p, end, vbuf, JS_UTF8_STRICT);
            if (p) { free(j->st_pending_dedup_key); j->st_pending_dedup_key = br_strndup_safe(vbuf->data, vbuf->len); }
        } else if (js_key_eq(k, klen, "rate_limit_json") && p < end && *p == '"') {
            buf_clear(vbuf); p = js_parse_string(p, end, vbuf, JS_UTF8_STRICT);
            if (p) { free(j->st_rate_limit_json); j->st_rate_limit_json = br_strndup_safe(vbuf->data, vbuf->len); }
        } else if (js_key_eq(k, klen, "last_event_ts_ms")) {
            p = js_parse_int_like(p, end, &j->st_last_event_ts_ms, NULL, JS_UTF8_STRICT);
        } else if (js_key_eq(k, klen, "is_running_hint")) {
            int64_t v = 0; p = js_parse_int_like(p, end, &v, NULL, JS_UTF8_STRICT); j->st_is_running_hint = (int)v;
        } else if (js_key_eq(k, klen, "turn_anchor_ms")) {
            p = js_parse_int_like(p, end, &j->st_turn_anchor_ms, NULL, JS_UTF8_STRICT);
        } else if (js_key_eq(k, klen, "pending_start_ms")) {
            p = js_parse_int_like(p, end, &j->st_pending_start_ms, NULL, JS_UTF8_STRICT);
        } else if (js_key_eq(k, klen, "prev_tot_in")) {
            p = js_parse_int_like(p, end, &j->st_prev_tot_in, NULL, JS_UTF8_STRICT);
        } else if (js_key_eq(k, klen, "prev_tot_cr")) {
            p = js_parse_int_like(p, end, &j->st_prev_tot_cr, NULL, JS_UTF8_STRICT);
        } else if (js_key_eq(k, klen, "prev_tot_cw")) {
            p = js_parse_int_like(p, end, &j->st_prev_tot_cw, NULL, JS_UTF8_STRICT);
        } else if (js_key_eq(k, klen, "prev_tot_out")) {
            p = js_parse_int_like(p, end, &j->st_prev_tot_out, NULL, JS_UTF8_STRICT);
        } else if (js_key_eq(k, klen, "prev_tot_reas")) {
            p = js_parse_int_like(p, end, &j->st_prev_tot_reas, NULL, JS_UTF8_STRICT);
        } else if (js_key_eq(k, klen, "prev_tot_all")) {
            p = js_parse_int_like(p, end, &j->st_prev_tot_all, NULL, JS_UTF8_STRICT);
        } else {
            p = js_skip_value(p, end, 2);
        }
        if (!p) return NULL;
        p = js_skip_ws(p, end);
        if (p >= end) return NULL;
        if (*p == '}') return p + 1;
        if (*p != ',') return NULL;
        p = js_skip_ws(p + 1, end);
    }
}

BR_EXPORT int br_scan_usage_files(const char *manifest_json, int max_threads, char **out_json) {
    if (!manifest_json || !out_json) return -1;
    *out_json = NULL;

    const char *p = manifest_json;
    const char *end = manifest_json + strlen(manifest_json);
    p = js_skip_ws(p, end);
    if (p >= end || *p != '[') return -1;
    p = js_skip_ws(p + 1, end);

    UsageFileJob *jobs = NULL;
    size_t n_jobs = 0, cap_jobs = 0;
    Buf kbuf, vbuf;
    buf_init(&kbuf); buf_init(&vbuf);

    if (p < end && *p != ']') {
        for (;;) {
            p = js_skip_ws(p, end);
            if (p >= end || *p != '{') goto err_parse;
            p = js_skip_ws(p + 1, end);

            if (n_jobs == cap_jobs) {
                size_t nc = cap_jobs ? cap_jobs * 2 : 64;
                UsageFileJob *nj = (UsageFileJob *)realloc(jobs, nc * sizeof(UsageFileJob));
                if (!nj) goto err_parse;
                jobs = nj;
                cap_jobs = nc;
            }
            UsageFileJob *j = &jobs[n_jobs++];
            memset(j, 0, sizeof(*j));
            j->fd = -1;
            j->out_cwd_idx = -1;
            strvec_init(&j->cwds);
            urowvec_init(&j->rows);
            bfvec_init(&j->backfills);

            if (p < end && *p != '}') {
                for (;;) {
                    const char *k = NULL; size_t klen = 0;
                    p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_STRICT);
                    if (!p) goto err_parse;
                    p = js_skip_ws(p, end);
                    if (p >= end || *p != ':') goto err_parse;
                    p = js_skip_ws(p + 1, end);

                    if (js_key_eq(k, klen, "agent") && p < end && *p == '"') {
                        buf_clear(&vbuf); p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                        if (p) j->agent_str = br_strndup_safe(vbuf.data, vbuf.len);
                    } else if (js_key_eq(k, klen, "path") && p < end && *p == '"') {
                        buf_clear(&vbuf); p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                        if (p) j->path = br_strndup_safe(vbuf.data, vbuf.len);
                    } else if (js_key_eq(k, klen, "fkey") && p < end && *p == '"') {
                        buf_clear(&vbuf); p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                        if (p) j->fkey = br_strndup_safe(vbuf.data, vbuf.len);
                    } else if (js_key_eq(k, klen, "start_offset")) {
                        p = js_parse_int_like(p, end, &j->start_offset, NULL, JS_UTF8_STRICT);
                    } else if (js_key_eq(k, klen, "mtime_ms")) {
                        p = js_parse_int_like(p, end, &j->mtime_ms, NULL, JS_UTF8_STRICT);
                    } else if (js_key_eq(k, klen, "state")) {
                        p = parse_usage_state_obj(p, end, j, &kbuf, &vbuf);
                    } else {
                        p = js_skip_value(p, end, 1);
                    }
                    if (!p) goto err_parse;
                    p = js_skip_ws(p, end);
                    if (p >= end) goto err_parse;
                    if (*p == '}') { p++; break; }
                    if (*p != ',') goto err_parse;
                    p = js_skip_ws(p + 1, end);
                }
            } else if (p < end && *p == '}') {
                p++;
            } else {
                goto err_parse;
            }

            if (!j->st_last_phase || !j->st_last_phase[0]) {
                free(j->st_last_phase);
                j->st_last_phase = br_strdup_safe("idle");
            }
            if (j->agent_str) {
                if (strcmp(j->agent_str, "codex") == 0) {
                    j->agent = UAGENT_CODEX;
                    if (!j->st_last_model || !j->st_last_model[0]) {
                        free(j->st_last_model);
                        j->st_last_model = br_strdup_safe("gpt-5.3-codex");
                    }
                } else if (strcmp(j->agent_str, "claude") == 0) {
                    j->agent = UAGENT_CLAUDE;
                } else if (strcmp(j->agent_str, "antigravity") == 0) {
                    j->agent = UAGENT_ANTIGRAVITY;
                } else if (strcmp(j->agent_str, "pi") == 0) {
                    j->agent = UAGENT_PI;
                } else {
                    j->agent = UAGENT_UNKNOWN;
                    j->fallback = 1;
                }
            } else {
                j->fallback = 1;
            }

            p = js_skip_ws(p, end);
            if (p >= end) goto err_parse;
            if (*p == ']') { p++; break; }
            if (*p != ',') goto err_parse;
            p++;
        }
    }
    buf_free(&kbuf); buf_free(&vbuf);

    /* Build work queue: open Codex/Claude FDs & split >16 MB files into nominal 16 MB slices (zero main-thread I/O!) */
    UsageWorkItem *items = NULL;
    size_t n_items = 0, cap_items = 0;

    for (size_t i = 0; i < n_jobs; i++) {
        UsageFileJob *j = &jobs[i];
        if (j->fallback || !j->path) continue;
        if (j->agent == UAGENT_CODEX || j->agent == UAGENT_CLAUDE) {
            int fd = open(j->path, O_RDONLY | O_CLOEXEC);
            if (fd < 0 || fstat(fd, &j->file_st) != 0 || !S_ISREG(j->file_st.st_mode) || j->file_st.st_size < 0) {
                if (fd >= 0) close(fd);
                j->io_error = 1;
                j->end_offset = j->start_offset;
                continue;
            }
#ifdef F_RDAHEAD
            (void)fcntl(fd, F_RDAHEAD, 1);
#endif
            j->fd = fd;
            j->file_size = (size_t)j->file_st.st_size;
            j->end_offset = (int64_t)j->file_size;
            if ((size_t)j->start_offset >= j->file_size) {
                j->end_offset = j->start_offset;
                close(j->fd); j->fd = -1;
                continue;
            }
            size_t rem = j->file_size - (size_t)j->start_offset;
            size_t first_slice_idx = n_items;
            size_t cur = (size_t)j->start_offset;
            if (rem > BR_CHUNK_THRESHOLD) {
                while (cur < j->file_size) {
                    size_t next = (cur + BR_CHUNK_SIZE < j->file_size) ? (cur + BR_CHUNK_SIZE) : j->file_size;
                    if (n_items == cap_items) {
                        size_t nc = cap_items ? cap_items * 2 : 128;
                        UsageWorkItem *ni = (UsageWorkItem *)realloc(items, nc * sizeof(UsageWorkItem));
                        if (!ni) goto err_exec;
                        items = ni;
                        cap_items = nc;
                    }
                    UsageWorkItem *wi = &items[n_items++];
                    memset(wi, 0, sizeof(*wi));
                    wi->file_idx = i;
                    wi->slice_idx = n_items - 1 - first_slice_idx;
                    wi->start = cur;
                    wi->end = next;
                    wi->is_chunked = 1;
                    cur = next;
                }
            } else {
                if (n_items == cap_items) {
                    size_t nc = cap_items ? cap_items * 2 : 128;
                    UsageWorkItem *ni = (UsageWorkItem *)realloc(items, nc * sizeof(UsageWorkItem));
                    if (!ni) goto err_exec;
                    items = ni;
                    cap_items = nc;
                }
                UsageWorkItem *wi = &items[n_items++];
                memset(wi, 0, sizeof(*wi));
                wi->file_idx = i;
                wi->slice_idx = 0;
                wi->start = cur;
                wi->end = j->file_size;
                wi->is_chunked = 0;
            }
            j->slice_offset_idx = first_slice_idx;
            j->num_slices = n_items - first_slice_idx;
        } else {
            /* Antigravity / Pi: 1 task per file */
            if (n_items == cap_items) {
                size_t nc = cap_items ? cap_items * 2 : 128;
                UsageWorkItem *ni = (UsageWorkItem *)realloc(items, nc * sizeof(UsageWorkItem));
                if (!ni) goto err_exec;
                items = ni;
                cap_items = nc;
            }
            UsageWorkItem *wi = &items[n_items++];
            memset(wi, 0, sizeof(*wi));
            wi->file_idx = i;
        }
    }

    /* LPT scheduling: run chunked 16MB slices first, then non-chunked files (zero tail stragglers!) */
    size_t *order = (size_t *)malloc((n_items ? n_items : 1) * sizeof(size_t));
    if (order) {
        size_t op = 0;
        for (size_t k = 0; k < n_items; k++) {
            if (items[k].is_chunked) order[op++] = k;
        }
        for (size_t k = 0; k < n_items; k++) {
            if (!items[k].is_chunked) order[op++] = k;
        }
    }
    UsageExecCtx ectx = {jobs, items, order};
    run_parallel(n_items, max_threads, usage_work_fn, &ectx);
    free(order);

    /* Sequential reduction for Codex & Claude files in ascending byte-offset order */
    for (size_t i = 0; i < n_jobs; i++) {
        UsageFileJob *j = &jobs[i];
        if (j->num_slices == 0) continue;
        if (j->agent == UAGENT_CODEX) {
            reduce_codex_slices(j, &items[j->slice_offset_idx], j->num_slices);
        } else if (j->agent == UAGENT_CLAUDE) {
            reduce_claude_slices(j, &items[j->slice_offset_idx], j->num_slices);
        }
        for (size_t s = 0; s < j->num_slices; s++) {
            cslice_free(&items[j->slice_offset_idx + s].codex_out);
            clslice_free(&items[j->slice_offset_idx + s].claude_out);
        }
        if (j->fd >= 0) { close(j->fd); j->fd = -1; }
    }
    free(items);
    items = NULL;

    /* Serialize compact JSON output */
    Buf out;
    buf_init(&out);
    buf_reserve(&out, 65536);
    buf_append_cstr(&out, "{\"files\":[");
    for (size_t i = 0; i < n_jobs; i++) {
        UsageFileJob *j = &jobs[i];
        if (i > 0) buf_push(&out, ',');
        buf_append_cstr(&out, "{\"fkey\":");
        buf_append_json_cstr(&out, j->fkey ? j->fkey : "");
        if (j->fallback) {
            buf_append_cstr(&out, ",\"fallback\":true}");
            continue;
        }
        if (j->io_error) {
            buf_append_cstr(&out, ",\"io_error\":true");
        }
        buf_append_cstr(&out, ",\"end_offset\":");
        buf_append_i64(&out, j->end_offset);

        /* cwds table */
        buf_append_cstr(&out, ",\"cwds\":[");
        for (size_t c = 0; c < j->cwds.len; c++) {
            if (c > 0) buf_push(&out, ',');
            buf_append_json_cstr(&out, j->cwds.items[c]);
        }
        buf_append_cstr(&out, "],\"state\":{\"session_id\":");
        buf_append_json_cstr(&out, j->st_session_id ? j->st_session_id : "");
        buf_append_cstr(&out, ",\"cwd_idx\":");
        buf_append_i64(&out, (int64_t)j->out_cwd_idx);
        buf_append_cstr(&out, ",\"last_model\":");
        buf_append_json_cstr(&out, j->st_last_model ? j->st_last_model : "");
        if (j->out_raw_title) {
            const char *rt = j->out_raw_title;
            size_t rt_len = strlen(rt);
            if (rt_len > 4096 &&
                memmem(rt, rt_len, "<USER_REQUEST>", 14) == NULL &&
                memmem(rt, 4096, "-----BEGIN ", 11) == NULL) {
                size_t cut = 4096;
                while (cut < rt_len && cut < 4608 && !is_ascii_ws((unsigned char)rt[cut])) cut++;
                /* Never split inside a UTF-8 multi-byte sequence */
                while (cut < rt_len && (((unsigned char)rt[cut]) & 0xC0) == 0x80) cut++;
                rt_len = cut;
            }
            buf_append_cstr(&out, ",\"raw_title\":");
            buf_append_json_str(&out, rt, rt_len);
        }
        buf_append_cstr(&out, ",\"last_event_ts_ms\":");
        buf_append_i64(&out, j->st_last_event_ts_ms);
        buf_append_cstr(&out, ",\"last_phase\":");
        buf_append_json_cstr(&out, j->st_last_phase ? j->st_last_phase : "idle");
        buf_append_cstr(&out, ",\"is_running_hint\":");
        buf_append_i64(&out, (int64_t)j->st_is_running_hint);
        buf_append_cstr(&out, ",\"turn_anchor_ms\":");
        buf_append_i64(&out, j->st_turn_anchor_ms);
        buf_append_cstr(&out, ",\"pending_dedup_key\":");
        buf_append_json_cstr(&out, j->st_pending_dedup_key ? j->st_pending_dedup_key : "");
        buf_append_cstr(&out, ",\"pending_start_ms\":");
        buf_append_i64(&out, j->st_pending_start_ms);
        buf_append_cstr(&out, ",\"prev_tot_in\":");
        buf_append_i64(&out, j->st_prev_tot_in);
        buf_append_cstr(&out, ",\"prev_tot_cr\":");
        buf_append_i64(&out, j->st_prev_tot_cr);
        buf_append_cstr(&out, ",\"prev_tot_cw\":");
        buf_append_i64(&out, j->st_prev_tot_cw);
        buf_append_cstr(&out, ",\"prev_tot_out\":");
        buf_append_i64(&out, j->st_prev_tot_out);
        buf_append_cstr(&out, ",\"prev_tot_reas\":");
        buf_append_i64(&out, j->st_prev_tot_reas);
        buf_append_cstr(&out, ",\"prev_tot_all\":");
        buf_append_i64(&out, j->st_prev_tot_all);
        if (j->out_raw_rl_json) {
            buf_append_cstr(&out, ",\"raw_rate_limits\":");
            buf_append_cstr(&out, j->out_raw_rl_json);
            buf_append_cstr(&out, ",\"rate_limit_ts_ms\":");
            buf_append_i64(&out, j->out_rl_ts_ms);
        }
        buf_append_cstr(&out, "}");
        /* Per-file string tables for compact row serialization (cuts wire JSON ~3x!) */
        StrVec tbl_models, tbl_sids, tbl_provs, tbl_kinds;
        strvec_init(&tbl_models); strvec_init(&tbl_sids); strvec_init(&tbl_provs); strvec_init(&tbl_kinds);
        Buf row_buf; buf_init(&row_buf);
        for (size_t r = 0; r < j->rows.len; r++) {
            UsageRow *rw = &j->rows.items[r];
            int32_t mi = cwd_table_intern(&tbl_models, rw->model ? rw->model : "", rw->model ? strlen(rw->model) : 0);
            int32_t si = cwd_table_intern(&tbl_sids, rw->session_id ? rw->session_id : "", rw->session_id ? strlen(rw->session_id) : 0);
            int32_t pi = cwd_table_intern(&tbl_provs, rw->provider ? rw->provider : "", rw->provider ? strlen(rw->provider) : 0);
            int32_t ki = cwd_table_intern(&tbl_kinds, rw->source_kind ? rw->source_kind : "", rw->source_kind ? strlen(rw->source_kind) : 0);
            if (r > 0) buf_push(&row_buf, ',');
            buf_push(&row_buf, '[');
            buf_append_json_cstr(&row_buf, rw->dedup_key); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, rw->ts_ms); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, (int64_t)mi); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, (int64_t)si); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, (int64_t)rw->cwd_idx); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, rw->in_tok); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, rw->out_tok); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, rw->cr_tok); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, rw->cw_tok); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, rw->reas_tok); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, rw->dur_ms); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, (int64_t)pi); buf_push(&row_buf, ',');
            buf_append_i64(&row_buf, (int64_t)ki); buf_push(&row_buf, ',');
            if (rw->has_prov_cost) buf_append_double(&row_buf, rw->prov_cost);
            else buf_append(&row_buf, "null", 4);
            buf_push(&row_buf, ']');
        }
        buf_append_cstr(&out, ",\"models\":[");
        for (size_t k = 0; k < tbl_models.len; k++) { if (k > 0) buf_push(&out, ','); buf_append_json_cstr(&out, tbl_models.items[k]); }
        buf_append_cstr(&out, "],\"sids\":[");
        for (size_t k = 0; k < tbl_sids.len; k++) { if (k > 0) buf_push(&out, ','); buf_append_json_cstr(&out, tbl_sids.items[k]); }
        buf_append_cstr(&out, "],\"provs\":[");
        for (size_t k = 0; k < tbl_provs.len; k++) { if (k > 0) buf_push(&out, ','); buf_append_json_cstr(&out, tbl_provs.items[k]); }
        buf_append_cstr(&out, "],\"kinds\":[");
        for (size_t k = 0; k < tbl_kinds.len; k++) { if (k > 0) buf_push(&out, ','); buf_append_json_cstr(&out, tbl_kinds.items[k]); }
        buf_append_cstr(&out, "],\"rows\":[");
        if (row_buf.len > 0) buf_append(&out, row_buf.data, row_buf.len);
        buf_free(&row_buf);
        strvec_free(&tbl_models); strvec_free(&tbl_sids); strvec_free(&tbl_provs); strvec_free(&tbl_kinds);
        buf_append_cstr(&out, "],\"backfills\":[");
        for (size_t b = 0; b < j->backfills.len; b++) {
            if (b > 0) buf_push(&out, ',');
            buf_push(&out, '[');
            buf_append_i64(&out, j->backfills.items[b].dur_ms);
            buf_push(&out, ',');
            buf_append_json_cstr(&out, j->backfills.items[b].dedup_key);
            buf_push(&out, ']');
        }
        buf_append_cstr(&out, "]}");
    }
    buf_append_cstr(&out, "]}");

    for (size_t i = 0; i < n_jobs; i++) usage_job_free(&jobs[i]);
    free(jobs);

    if (out.oom) {
        buf_free(&out);
        return -1;
    }
    *out_json = out.data;
    return 0;

err_exec:
    for (size_t i = 0; i < n_items; i++) {
        cslice_free(&items[i].codex_out);
        clslice_free(&items[i].claude_out);
    }
    free(items);
err_parse:
    buf_free(&kbuf); buf_free(&vbuf);
    for (size_t i = 0; i < n_jobs; i++) usage_job_free(&jobs[i]);
    free(jobs);
    return -1;
}

/* =========================================================================
 * Kernel 2: br_scan_transcripts_lite
 * 8-core Antigravity transcript.jsonl + transcript_full.jsonl lite telemetry scanner.
 * Matches session_store.py:parse_transcript_file(..., lite_telemetry=True) bit-for-bit.
 * ========================================================================= */

#define BR_MAX_TRANSCRIPT_LINE_CHARS    (512 * 1024)
#define BR_FULL_TRANSCRIPT_BYTE_BUDGET  (64ULL * 1024ULL * 1024ULL)
#define BR_MAX_FULL_TRANSCRIPT_LINE     (4ULL * 1024ULL * 1024ULL)

static int c_ascii_casecmp_n(const char *a, const char *b, size_t n) {
    for (size_t i = 0; i < n; i++) {
        int ca = (unsigned char)ascii_tolower((unsigned char)a[i]);
        int cb = (unsigned char)ascii_tolower((unsigned char)b[i]);
        if (ca != cb) return ca - cb;
    }
    return 0;
}

/* SIMD-accelerated case-insensitive search for "preactivated_skills" or "user_selected_skills"
 * via Apple libc memchr(p, '_', rem) (~40 GB/s). */
static int has_skills_tag_ci(const char *s, size_t len) {
    const char *p = s;
    const char *end = s + len;
    while (p < end) {
        const char *u = (const char *)memchr(p, '_', (size_t)(end - p));
        if (!u) return 0;
        if ((size_t)(end - u) >= 7 && c_ascii_casecmp_n(u + 1, "skills", 6) == 0) {
            size_t before = (size_t)(u - s);
            if (before >= 12 && c_ascii_casecmp_n(u - 12, "preactivated", 12) == 0) return 1;
            if (before >= 13 && c_ascii_casecmp_n(u - 13, "user_selected", 13) == 0) return 1;
        }
        p = u + 1;
    }
    return 0;
}

static const char *c_memcasemem(const char *hay, size_t hlen, const char *needle, size_t nlen) {
    if (nlen == 0) return hay;
    if (nlen > hlen) return NULL;
    unsigned char first = (unsigned char)ascii_tolower((unsigned char)needle[0]);
    for (size_t i = 0; i + nlen <= hlen; i++) {
        if ((unsigned char)ascii_tolower((unsigned char)hay[i]) == first) {
            if (c_ascii_casecmp_n(hay + i, needle, nlen) == 0) return hay + i;
        }
    }
    return NULL;
}

/* Matches session_store.py:unquote_arg + _as_str for JSON value at p..end.
 * Writes unquoted string into out_str, sets *out_bool_truthy for IsSkillFile,
 * and optionally parses skill_names list into out_list (if non-NULL). */
static const char *js_parse_tel_arg_val(
    const char *p, const char *end,
    Buf *out_str,
    int *out_bool_truthy,
    StrVec *out_list,
    JsUtf8Mode mode
) {
    if (out_str) buf_clear(out_str);
    if (out_bool_truthy) *out_bool_truthy = 0;
    p = js_skip_ws(p, end);
    if (p >= end) return NULL;

    if (*p == '"') {
        Buf raw;
        buf_init(&raw);
        const char *after = js_parse_string(p, end, &raw, mode);
        if (!after) { buf_free(&raw); return NULL; }

        /* unquote_arg logic on decoded string `raw` */
        const char *s = raw.data ? raw.data : "";
        size_t slen = raw.len;
        const char *ts = s;
        size_t tlen = slen;
        trim_ascii_ws(&ts, &tlen);
        if (tlen == 0) {
            buf_free(&raw);
            return after;
        }
        char c0 = ts[0];
        int try_json = (c0 == '"' || c0 == '{' || c0 == '[' || c0 == 't' || c0 == 'f' || c0 == 'n' ||
                        (c0 >= '0' && c0 <= '9') || (c0 == '-' && tlen > 1 && ts[1] >= '0' && ts[1] <= '9'));
        if (try_json) {
            const char *jp = ts;
            const char *jend = ts + tlen;
            if (c0 == '"') {
                Buf inner; buf_init(&inner);
                const char *ja = js_parse_string(jp, jend, &inner, JS_UTF8_REPLACE);
                if (ja && js_skip_ws(ja, jend) == jend) {
                    if (out_str) buf_append(out_str, inner.data ? inner.data : "", inner.len);
                    if (out_bool_truthy) *out_bool_truthy = (inner.len > 0);
                    if (out_list && inner.len > 0) strvec_push(out_list, inner.data, inner.len);
                    buf_free(&inner);
                    buf_free(&raw);
                    return after;
                }
                buf_free(&inner);
            } else if (c0 == '[') {
                if (out_list) {
                    const char *ja = js_skip_ws(jp + 1, jend);
                    StrVec tmp_list; strvec_init(&tmp_list);
                    int ok = 1;
                    if (ja < jend && *ja == ']') {
                        ja++;
                    } else {
                        Buf ib; buf_init(&ib);
                        for (;;) {
                            ja = js_skip_ws(ja, jend);
                            if (ja >= jend) { ok = 0; break; }
                            if (*ja == '"') {
                                buf_clear(&ib);
                                ja = js_parse_string(ja, jend, &ib, JS_UTF8_REPLACE);
                                if (!ja) { ok = 0; break; }
                                strvec_push(&tmp_list, ib.data ? ib.data : "", ib.len);
                            } else {
                                const char *vs = ja;
                                ja = js_skip_value(ja, jend, 2);
                                if (!ja) { ok = 0; break; }
                                strvec_push(&tmp_list, vs, (size_t)(ja - vs));
                            }
                            ja = js_skip_ws(ja, jend);
                            if (ja >= jend) { ok = 0; break; }
                            if (*ja == ']') { ja++; break; }
                            if (*ja != ',') { ok = 0; break; }
                            ja++;
                        }
                        buf_free(&ib);
                    }
                    if (ok && js_skip_ws(ja, jend) == jend) {
                        for (size_t li = 0; li < tmp_list.len; li++) {
                            strvec_push(out_list, tmp_list.items[li], strlen(tmp_list.items[li]));
                        }
                        if (out_bool_truthy) *out_bool_truthy = (tmp_list.len > 0);
                        strvec_free(&tmp_list);
                        buf_free(&raw);
                        return after;
                    }
                    strvec_free(&tmp_list);
                } else {
                    const char *ja = js_skip_value(jp, jend, 1);
                    if (ja && js_skip_ws(ja, jend) == jend) {
                        if (out_str) buf_append(out_str, ts, tlen);
                        if (out_bool_truthy) {
                            const char *q = js_skip_ws(jp + 1, jend);
                            *out_bool_truthy = !(q < jend && *q == ']');
                        }
                        buf_free(&raw);
                        return after;
                    }
                }
            } else if (c0 == 't' && tlen == 4 && memcmp(ts, "true", 4) == 0) {
                if (out_str) buf_append(out_str, "true", 4);
                if (out_bool_truthy) *out_bool_truthy = 1;
                buf_free(&raw);
                return after;
            } else if (c0 == 'f' && tlen == 5 && memcmp(ts, "false", 5) == 0) {
                if (out_str) buf_append(out_str, "false", 5);
                if (out_bool_truthy) *out_bool_truthy = 0;
                buf_free(&raw);
                return after;
            } else if (c0 == 'n' && tlen == 4 && memcmp(ts, "null", 4) == 0) {
                if (out_bool_truthy) *out_bool_truthy = 0;
                buf_free(&raw);
                return after;
            } else {
                const char *ja = js_skip_value(jp, jend, 1);
                if (ja && js_skip_ws(ja, jend) == jend) {
                    if (out_str) buf_append(out_str, ts, tlen);
                    if (out_bool_truthy) {
                        int tr = 0;
                        js_parse_truthy(jp, jend, &tr, JS_UTF8_REPLACE);
                        *out_bool_truthy = tr;
                    }
                    buf_free(&raw);
                    return after;
                }
            }
        }
        /* Fallback unquote when s starts with '"' */
        if (c0 == '"') {
            const char *in_s = ts + 1;
            size_t in_n = tlen - 1;
            if (tlen >= 2 && ts[tlen - 1] == '"' && !(tlen >= 3 && ts[tlen - 2] == '\\')) {
                in_n = tlen - 2;
            }
            Buf unq; buf_init(&unq);
            for (size_t i = 0; i < in_n; ) {
                if (in_s[i] == '\\' && i + 1 < in_n) {
                    if (in_s[i + 1] == '"') { buf_push(&unq, '"'); i += 2; continue; }
                    if (in_s[i + 1] == 'n') { buf_push(&unq, '\n'); i += 2; continue; }
                    if (in_s[i + 1] == '\\') { buf_push(&unq, '\\'); i += 2; continue; }
                }
                buf_push(&unq, in_s[i++]);
            }
            if (out_str) buf_append(out_str, unq.data ? unq.data : "", unq.len);
            if (out_bool_truthy) *out_bool_truthy = (unq.len > 0);
            if (out_list && unq.len > 0) strvec_push(out_list, unq.data, unq.len);
            buf_free(&unq);
            buf_free(&raw);
            return after;
        }
        /* Plain unquoted string -> return original value */
        if (out_str) buf_append(out_str, s, slen);
        if (out_bool_truthy) *out_bool_truthy = (slen > 0);
        if (out_list && slen > 0) strvec_push(out_list, s, slen);
        buf_free(&raw);
        return after;
    }

    /* Non-string JSON values */
    if (*p == '[' && out_list) {
        p = js_skip_ws(p + 1, end);
        if (p < end && *p == ']') return p + 1;
        Buf ib; buf_init(&ib);
        for (;;) {
            p = js_skip_ws(p, end);
            if (p >= end) { buf_free(&ib); return NULL; }
            if (*p == '"') {
                buf_clear(&ib);
                p = js_parse_string(p, end, &ib, mode);
                if (!p) { buf_free(&ib); return NULL; }
                strvec_push(out_list, ib.data ? ib.data : "", ib.len);
            } else {
                const char *vs = p;
                p = js_skip_value(p, end, 2);
                if (!p) { buf_free(&ib); return NULL; }
                strvec_push(out_list, vs, (size_t)(p - vs));
            }
            p = js_skip_ws(p, end);
            if (p >= end) { buf_free(&ib); return NULL; }
            if (*p == ']') { buf_free(&ib); return p + 1; }
            if (*p != ',') { buf_free(&ib); return NULL; }
            p++;
        }
    }
    if (*p == 't' && end - p >= 4 && memcmp(p, "true", 4) == 0) {
        if (out_str) buf_append(out_str, "true", 4);
        if (out_bool_truthy) *out_bool_truthy = 1;
        return p + 4;
    }
    if (*p == 'f' && end - p >= 5 && memcmp(p, "false", 5) == 0) {
        if (out_str) buf_append(out_str, "false", 5);
        if (out_bool_truthy) *out_bool_truthy = 0;
        return p + 5;
    }
    if (*p == 'n' && end - p >= 4 && memcmp(p, "null", 4) == 0) {
        return p + 4;
    }
    const char *vs = p;
    const char *after = js_skip_value(p, end, 1);
    if (!after) return NULL;
    if (out_str) buf_append(out_str, vs, (size_t)(after - vs));
    if (out_bool_truthy) {
        int tr = 0;
        js_parse_truthy(vs, after, &tr, mode);
        *out_bool_truthy = tr;
    }
    return after;
}

/* Compact representation of one tool_call for lite_telemetry */
typedef struct {
    char  *name;
    char  *server_name; /* ServerName / server_name / serverName */
    char  *cwd;         /* Cwd / cwd */
    /* Ordered path keys: SearchPath, SearchDirectory, DirectoryPath, AbsolutePath, TargetFile, Path, path */
    char  *pk_vals[7];
    char  *file_val;    /* File */
    char  *file_path;   /* file_path */
    int    is_skill_file;
    StrVec skill_names; /* skill_names / skillNames */
    char  *arg_name;    /* name */
    char  *arg_sk_name; /* skill_name */
} TelToolCall;

static void tel_tc_free(TelToolCall *tc) {
    free(tc->name);
    free(tc->server_name);
    free(tc->cwd);
    for (int i = 0; i < 7; i++) free(tc->pk_vals[i]);
    free(tc->file_val);
    free(tc->file_path);
    strvec_free(&tc->skill_names);
    free(tc->arg_name);
    free(tc->arg_sk_name);
}

typedef struct {
    TelToolCall *items;
    size_t       len;
    size_t       cap;
} TelCallVec;

static void tel_cvec_init(TelCallVec *v) { v->items = NULL; v->len = 0; v->cap = 0; }
static void tel_cvec_free(TelCallVec *v) {
    for (size_t i = 0; i < v->len; i++) tel_tc_free(&v->items[i]);
    free(v->items);
    v->items = NULL; v->len = 0; v->cap = 0;
}

static TelToolCall *tel_cvec_push(TelCallVec *v) {
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : 8;
        TelToolCall *ni = (TelToolCall *)realloc(v->items, nc * sizeof(TelToolCall));
        if (!ni) return NULL;
        v->items = ni;
        v->cap = nc;
    }
    TelToolCall *tc = &v->items[v->len++];
    memset(tc, 0, sizeof(*tc));
    strvec_init(&tc->skill_names);
    return tc;
}

static const char *parse_tel_one_tool_call(
    const char *p, const char *end,
    TelToolCall *out,
    Buf *kbuf, Buf *vbuf,
    JsUtf8Mode mode
) {
    p = js_skip_ws(p, end);
    if (p >= end || *p != '{') return NULL;
    p = js_skip_ws(p + 1, end);
    if (p < end && *p == '}') return p + 1;

    /* Precedence tracking for OR-chained args */
    int got_srv = 0; /* 3=ServerName, 2=server_name, 1=serverName */
    int got_cwd = 0; /* 2=Cwd, 1=cwd */
    int got_sklist = 0; /* 2=skill_names, 1=skillNames */

    for (;;) {
        const char *k = NULL; size_t klen = 0;
        p = js_parse_key(p, end, &k, &klen, kbuf, mode);
        if (!p) return NULL;
        p = js_skip_ws(p, end);
        if (p >= end || *p != ':') return NULL;
        p = js_skip_ws(p + 1, end);

        if (js_key_eq(k, klen, "name") && p < end && *p == '"') {
            buf_clear(vbuf);
            p = js_parse_string(p, end, vbuf, mode);
            if (!p) return NULL;
            free(out->name);
            out->name = br_strndup_safe(vbuf->data ? vbuf->data : "", vbuf->len);
        } else if (js_key_eq(k, klen, "args") && p < end && *p == '{') {
            p = js_skip_ws(p + 1, end);
            if (p < end && *p != '}') {
                for (;;) {
                    const char *ak = NULL; size_t aklen = 0;
                    p = js_parse_key(p, end, &ak, &aklen, kbuf, mode);
                    if (!p) return NULL;
                    p = js_skip_ws(p, end);
                    if (p >= end || *p != ':') return NULL;
                    p = js_skip_ws(p + 1, end);

                    int pk_idx = -1;
                    if (js_key_eq(ak, aklen, "SearchPath")) pk_idx = 0;
                    else if (js_key_eq(ak, aklen, "SearchDirectory")) pk_idx = 1;
                    else if (js_key_eq(ak, aklen, "DirectoryPath")) pk_idx = 2;
                    else if (js_key_eq(ak, aklen, "AbsolutePath")) pk_idx = 3;
                    else if (js_key_eq(ak, aklen, "TargetFile")) pk_idx = 4;
                    else if (js_key_eq(ak, aklen, "Path")) pk_idx = 5;
                    else if (js_key_eq(ak, aklen, "path")) pk_idx = 6;

                    if (pk_idx >= 0) {
                        p = js_parse_tel_arg_val(p, end, vbuf, NULL, NULL, mode);
                        if (p && vbuf->len > 0) {
                            free(out->pk_vals[pk_idx]);
                            out->pk_vals[pk_idx] = br_strndup_safe(vbuf->data, vbuf->len);
                        }
                    } else if (js_key_eq(ak, aklen, "File")) {
                        p = js_parse_tel_arg_val(p, end, vbuf, NULL, NULL, mode);
                        if (p && vbuf->len > 0) { free(out->file_val); out->file_val = br_strndup_safe(vbuf->data, vbuf->len); }
                    } else if (js_key_eq(ak, aklen, "file_path")) {
                        p = js_parse_tel_arg_val(p, end, vbuf, NULL, NULL, mode);
                        if (p && vbuf->len > 0) { free(out->file_path); out->file_path = br_strndup_safe(vbuf->data, vbuf->len); }
                    } else if (js_key_eq(ak, aklen, "Cwd")) {
                        p = js_parse_tel_arg_val(p, end, vbuf, NULL, NULL, mode);
                        if (p && vbuf->len > 0) { free(out->cwd); out->cwd = br_strndup_safe(vbuf->data, vbuf->len); got_cwd = 2; }
                    } else if (js_key_eq(ak, aklen, "cwd")) {
                        p = js_parse_tel_arg_val(p, end, vbuf, NULL, NULL, mode);
                        if (p && vbuf->len > 0 && got_cwd < 2) { free(out->cwd); out->cwd = br_strndup_safe(vbuf->data, vbuf->len); got_cwd = 1; }
                    } else if (js_key_eq(ak, aklen, "ServerName")) {
                        p = js_parse_tel_arg_val(p, end, vbuf, NULL, NULL, mode);
                        if (p && vbuf->len > 0) { free(out->server_name); out->server_name = br_strndup_safe(vbuf->data, vbuf->len); got_srv = 3; }
                    } else if (js_key_eq(ak, aklen, "server_name")) {
                        p = js_parse_tel_arg_val(p, end, vbuf, NULL, NULL, mode);
                        if (p && vbuf->len > 0 && got_srv < 3) { free(out->server_name); out->server_name = br_strndup_safe(vbuf->data, vbuf->len); got_srv = 2; }
                    } else if (js_key_eq(ak, aklen, "serverName")) {
                        p = js_parse_tel_arg_val(p, end, vbuf, NULL, NULL, mode);
                        if (p && vbuf->len > 0 && got_srv < 2) { free(out->server_name); out->server_name = br_strndup_safe(vbuf->data, vbuf->len); got_srv = 1; }
                    } else if (js_key_eq(ak, aklen, "IsSkillFile")) {
                        int truthy = 0;
                        p = js_parse_tel_arg_val(p, end, NULL, &truthy, NULL, mode);
                        if (p) out->is_skill_file = truthy;
                    } else if (js_key_eq(ak, aklen, "skill_names")) {
                        StrVec tmp; strvec_init(&tmp);
                        p = js_parse_tel_arg_val(p, end, NULL, NULL, &tmp, mode);
                        if (p && tmp.len > 0) {
                            strvec_free(&out->skill_names);
                            out->skill_names = tmp;
                            got_sklist = 2;
                        } else {
                            strvec_free(&tmp);
                        }
                    } else if (js_key_eq(ak, aklen, "skillNames")) {
                        StrVec tmp; strvec_init(&tmp);
                        p = js_parse_tel_arg_val(p, end, NULL, NULL, &tmp, mode);
                        if (p && tmp.len > 0 && got_sklist < 2) {
                            strvec_free(&out->skill_names);
                            out->skill_names = tmp;
                            got_sklist = 1;
                        } else {
                            strvec_free(&tmp);
                        }
                    } else if (js_key_eq(ak, aklen, "name")) {
                        p = js_parse_tel_arg_val(p, end, vbuf, NULL, NULL, mode);
                        if (p && vbuf->len > 0) { free(out->arg_name); out->arg_name = br_strndup_safe(vbuf->data, vbuf->len); }
                    } else if (js_key_eq(ak, aklen, "skill_name")) {
                        p = js_parse_tel_arg_val(p, end, vbuf, NULL, NULL, mode);
                        if (p && vbuf->len > 0) { free(out->arg_sk_name); out->arg_sk_name = br_strndup_safe(vbuf->data, vbuf->len); }
                    } else {
                        p = js_skip_value(p, end, 4);
                    }
                    if (!p) return NULL;
                    p = js_skip_ws(p, end);
                    if (p >= end) return NULL;
                    if (*p == '}') { p++; break; }
                    if (*p != ',') return NULL;
                    p = js_skip_ws(p + 1, end);
                }
            } else if (p < end && *p == '}') {
                p++;
            } else {
                return NULL;
            }
        } else {
            p = js_skip_value(p, end, 3);
        }
        if (!p) return NULL;
        p = js_skip_ws(p, end);
        if (p >= end) return NULL;
        if (*p == '}') return p + 1;
        if (*p != ',') return NULL;
        p = js_skip_ws(p + 1, end);
    }
}

static const char *parse_tel_tool_calls_list(
    const char *p, const char *end,
    TelCallVec *out,
    Buf *kbuf, Buf *vbuf,
    JsUtf8Mode mode
) {
    p = js_skip_ws(p, end);
    if (p >= end || *p != '[') return js_skip_value(p, end, 2);
    p = js_skip_ws(p + 1, end);
    if (p < end && *p == ']') return p + 1;
    for (;;) {
        p = js_skip_ws(p, end);
        if (p < end && *p == '{') {
            TelToolCall *tc = tel_cvec_push(out);
            if (!tc) return NULL;
            p = parse_tel_one_tool_call(p, end, tc, kbuf, vbuf, mode);
            if (!p) return NULL;
        } else {
            p = js_skip_value(p, end, 2);
            if (!p) return NULL;
        }
        p = js_skip_ws(p, end);
        if (p >= end) return NULL;
        if (*p == ']') return p + 1;
        if (*p != ',') return NULL;
        p++;
    }
}

/* Slim captured event for one transcript.jsonl line */
typedef struct {
    int        has_valid_si;
    int64_t    step_index;
    int        trunc_tool_calls;
    int        approx_tool_calls;
    char      *created_at;
    StrVec     workspace_paths;
    char      *cwd;
    char      *ev_type;
    char      *ev_content; /* only retained when USER_INPUT or has connected-folders or preactivated */
    char      *user_fallback_in; /* lastUserInput / userMessage */
    TelCallVec calls;
    int        has_legacy_tc;
    TelToolCall legacy_tc;
} TelEvent;

static void tel_ev_free(TelEvent *e) {
    free(e->created_at);
    strvec_free(&e->workspace_paths);
    free(e->cwd);
    free(e->ev_type);
    free(e->ev_content);
    free(e->user_fallback_in);
    tel_cvec_free(&e->calls);
    if (e->has_legacy_tc) tel_tc_free(&e->legacy_tc);
}

/* Hydrated step_index -> TelCallVec map */
typedef struct {
    int64_t    step_index;
    int        hydrated;
    int        approx;
    TelCallVec calls;
} HydratedStep;

static HydratedStep *find_hstep(HydratedStep *arr, size_t n, int64_t si) {
    for (size_t i = 0; i < n; i++) {
        if (arr[i].step_index == si) return &arr[i];
    }
    return NULL;
}

/* Matches _load_full_tool_calls_by_step in session_store.py:2210-2285. */
static int hydrate_from_full_jsonl(
    const char *transcript_path,
    HydratedStep *needed,
    size_t n_needed,
    int *out_io_err
) {
    *out_io_err = 0;
    if (n_needed == 0) return 0;

    /* Construct sibling transcript_full.jsonl path */
    const char *slash = strrchr(transcript_path, '/');
    size_t dir_len = slash ? (size_t)(slash - transcript_path) : 0;
    Buf full_p, parent_p;
    buf_init(&full_p); buf_init(&parent_p);
    if (dir_len > 0) {
        buf_append(&parent_p, transcript_path, dir_len);
        buf_append(&full_p, transcript_path, dir_len);
        buf_push(&full_p, '/');
    } else {
        buf_push(&parent_p, '.');
    }
    buf_append_cstr(&full_p, "transcript_full.jsonl");

    struct stat lst;
    if (lstat(full_p.data, &lst) != 0) {
        if (errno != ENOENT && errno != ENOTDIR) *out_io_err = 1;
        buf_free(&full_p); buf_free(&parent_p);
        goto mark_missing_approx;
    }
    if (S_ISLNK(lst.st_mode) || !S_ISREG(lst.st_mode)) {
        buf_free(&full_p); buf_free(&parent_p);
        goto mark_missing_approx;
    }

    char parent_real[PATH_MAX], full_real[PATH_MAX];
    if (!realpath(parent_p.data, parent_real) || !realpath(full_p.data, full_real)) {
        *out_io_err = 1;
        buf_free(&full_p); buf_free(&parent_p);
        goto mark_missing_approx;
    }
    /* Check dirname(full_real) == parent_real */
    char *fslash = strrchr(full_real, '/');
    size_t fdir_len = fslash ? (size_t)(fslash - full_real) : 0;
    size_t plen = strlen(parent_real);
    while (plen > 1 && parent_real[plen - 1] == '/') plen--;
    if (fdir_len != plen || memcmp(full_real, parent_real, plen) != 0) {
        buf_free(&full_p); buf_free(&parent_p);
        goto mark_missing_approx;
    }
    buf_free(&parent_p);

    int oflags = O_RDONLY | O_CLOEXEC;
#ifdef O_NOFOLLOW
    oflags |= O_NOFOLLOW;
#endif
    int fd = open(full_p.data, oflags);
    buf_free(&full_p);
    if (fd < 0) {
        *out_io_err = 1;
        goto mark_missing_approx;
    }
    struct stat fst;
    if (fstat(fd, &fst) != 0 || !S_ISREG(fst.st_mode)) {
        close(fd);
        goto mark_missing_approx;
    }
    size_t fsize = (size_t)fst.st_size;
    if (fsize == 0) {
        close(fd);
        goto mark_missing_approx;
    }
#ifdef F_RDAHEAD
    (void)fcntl(fd, F_RDAHEAD, 1);
#endif
    SliceLineReader slr;
    if (!slr_init(&slr, NULL, fd, fsize, 0, fsize, 1, 256 * 1024)) {
        close(fd);
        *out_io_err = 1;
        goto mark_missing_approx;
    }

    Buf kbuf, vbuf;
    buf_init(&kbuf); buf_init(&vbuf);

    size_t bread = 0;
    size_t hydrated_cnt = 0;
    const char *line = NULL;
    size_t llen = 0, lstart_unused = 0;
    while (slr_next_line(&slr, &line, &llen, &lstart_unused)) {
        if (llen == 0) continue;

        bread += llen;
        if (bread > BR_FULL_TRANSCRIPT_BYTE_BUDGET) break;

        if (llen > BR_MAX_FULL_TRANSCRIPT_LINE) {
            /* Scan first 512 bytes for "step_index"\s*:\s*(\d+) */
            size_t head_n = llen < 512 ? llen : 512;
            const char *m = (const char *)memmem(line, head_n, "\"step_index\"", 12);
            if (m) {
                const char *q = m + 12;
                const char *hend = line + head_n;
                while (q < hend && is_ascii_ws((unsigned char)*q)) q++;
                if (q < hend && *q == ':') {
                    q++;
                    while (q < hend && is_ascii_ws((unsigned char)*q)) q++;
                    if (q < hend && *q >= '0' && *q <= '9') {
                        int64_t si = 0;
                        while (q < hend && *q >= '0' && *q <= '9') { si = si * 10 + (*q - '0'); q++; }
                        HydratedStep *hs = find_hstep(needed, n_needed, si);
                        if (hs) hs->approx = 1;
                    }
                }
            }
            continue;
        }

        const char *st = line;
        size_t stlen = llen;
        trim_ascii_ws(&st, &stlen);
        if (stlen < 2 || st[0] != '{') continue;

        /* Fast skip {"step_index":NNN, when NNN not in needed BEFORE scanning full line for tool_calls */
        if (stlen > 15 && memcmp(st, "{\"step_index\":", 14) == 0) {
            size_t pe = 14;
            while (pe < stlen && st[pe] >= '0' && st[pe] <= '9') pe++;
            if (pe > 14 && pe < stlen && (st[pe] == ',' || st[pe] == '}')) {
                int64_t si_fast = 0;
                for (size_t di = 14; di < pe; di++) si_fast = si_fast * 10 + (st[di] - '0');
                if (!find_hstep(needed, n_needed, si_fast) &&
                    !memmem(st + pe, stlen - pe, "\"step_index\"", 12)) {
                    continue;
                }
            }
        }

        if (!memmem(st, stlen, "\"tool_calls\"", 12) && !memmem(st, stlen, "\\u", 2)) continue;

        const char *p = js_skip_ws(st + 1, st + stlen);
        const char *end = st + stlen;
        int has_si = 0;
        int64_t si_val = 0;
        int has_tcs = 0;
        TelCallVec parsed_tcs;
        tel_cvec_init(&parsed_tcs);
        int valid = 1;

        if (p < end && *p != '}') {
            for (;;) {
                const char *k = NULL; size_t klen = 0;
                p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_REPLACE);
                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end || *p != ':') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);

                if (js_key_eq(k, klen, "step_index")) {
                    int strict_int = 0;
                    p = js_parse_int_like(p, end, &si_val, &strict_int, JS_UTF8_REPLACE);
                    if (p && strict_int) has_si = 1;
                } else if (js_key_eq(k, klen, "tool_calls") && p < end && *p == '[') {
                    has_tcs = 1;
                    p = parse_tel_tool_calls_list(p, end, &parsed_tcs, &kbuf, &vbuf, JS_UTF8_REPLACE);
                } else {
                    p = js_skip_value(p, end, 1);
                }
                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end) { valid = 0; break; }
                if (*p == '}') { p++; break; }
                if (*p != ',') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);
            }
        } else if (p < end && *p == '}') {
            p++;
        } else {
            valid = 0;
        }

        if (valid && js_skip_ws(p, end) == end && has_si && has_tcs) {
            HydratedStep *hs = find_hstep(needed, n_needed, si_val);
            if (hs) {
                if (!hs->hydrated) hydrated_cnt++;
                tel_cvec_free(&hs->calls);
                hs->calls = parsed_tcs;
                hs->hydrated = 1;
                if (hydrated_cnt >= n_needed) break;
                continue;
            }
        }
        tel_cvec_free(&parsed_tcs);
    }

    buf_free(&kbuf); buf_free(&vbuf);
    slr_free(&slr);
    close(fd);

mark_missing_approx:
    {
        int any_approx = 0;
        for (size_t i = 0; i < n_needed; i++) {
            if (!needed[i].hydrated || needed[i].approx) {
                needed[i].approx = 1;
                any_approx = 1;
            }
        }
        return any_approx;
    }
}

/* Telemetry output structs per transcript */
typedef struct {
    char  *key;
    int64_t count;
} StrCount;

typedef struct {
    StrCount *items;
    size_t    len;
    size_t    cap;
} StrCountVec;

static void scvec_free(StrCountVec *v) {
    for (size_t i = 0; i < v->len; i++) free(v->items[i].key);
    free(v->items);
    memset(v, 0, sizeof(*v));
}

static void scvec_inc(StrCountVec *v, const char *key, size_t klen) {
    for (size_t i = 0; i < v->len; i++) {
        if (strlen(v->items[i].key) == klen && memcmp(v->items[i].key, key, klen) == 0) {
            v->items[i].count++;
            return;
        }
    }
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : 16;
        StrCount *ni = (StrCount *)realloc(v->items, nc * sizeof(StrCount));
        if (!ni) return;
        v->items = ni;
        v->cap = nc;
    }
    v->items[v->len].key = br_strndup_safe(key, klen);
    v->items[v->len].count = 1;
    v->len++;
}

static int strvec_contains_exact(const StrVec *v, const char *s, size_t n) {
    for (size_t i = 0; i < v->len; i++) {
        if (strlen(v->items[i]) == n && memcmp(v->items[i], s, n) == 0) return 1;
    }
    return 0;
}

typedef struct {
    char   *path;
    char   *slug;
    char   *prefix; /* NULL means omit "prefix" key */
    int     has_step;
    int64_t step;
    char   *tool;
    int     has_ts;
    double  ts;
    int     has_is_skill_flag;
    int     is_skill_flag;
} TelSkillRead;

typedef struct {
    char  *token;
    int    has_ts;
    double ts;
} TelPromptMention;

typedef struct {
    char   *path;
    int64_t turn;
} TelRepoWrite;

typedef struct {
    char   *path;
    int64_t edit_count;
    int64_t last_turn;
    int     approx;
} TelWriteStat;

typedef struct {
    char *path;
    int   is_child;

    int   io_error;
    int   missing;
    int   approx;

    StrVec ws_hints;
    StrVec tp_hints;

    TelSkillRead *skill_reads;
    size_t        sr_len, sr_cap;

    TelPromptMention *prompt_mentions;
    size_t            pm_len, pm_cap;

    StrCountVec mcp_counts;
    StrVec      mcp_invocations;
    StrCountVec tool_prefixes;

    TelRepoWrite *repo_writes;
    size_t        rw_len, rw_cap;

    TelWriteStat *write_stats;
    size_t        ws_len, ws_cap;
} TelFileJob;

static void tel_job_free(TelFileJob *j) {
    free(j->path);
    strvec_free(&j->ws_hints);
    strvec_free(&j->tp_hints);
    for (size_t i = 0; i < j->sr_len; i++) {
        free(j->skill_reads[i].path);
        free(j->skill_reads[i].slug);
        free(j->skill_reads[i].prefix);
        free(j->skill_reads[i].tool);
    }
    free(j->skill_reads);
    for (size_t i = 0; i < j->pm_len; i++) free(j->prompt_mentions[i].token);
    free(j->prompt_mentions);
    scvec_free(&j->mcp_counts);
    strvec_free(&j->mcp_invocations);
    scvec_free(&j->tool_prefixes);
    for (size_t i = 0; i < j->rw_len; i++) free(j->repo_writes[i].path);
    free(j->repo_writes);
    for (size_t i = 0; i < j->ws_len; i++) free(j->write_stats[i].path);
    free(j->write_stats);
}

static void tel_push_sr(
    TelFileJob *j, const char *path, const char *slug, const char *prefix,
    int has_step, int64_t step, const char *tool, int has_ts, double ts,
    int has_is_skill_flag, int is_skill_flag
) {
    if (j->sr_len == j->sr_cap) {
        size_t nc = j->sr_cap ? j->sr_cap * 2 : 16;
        TelSkillRead *ni = (TelSkillRead *)realloc(j->skill_reads, nc * sizeof(TelSkillRead));
        if (!ni) return;
        j->skill_reads = ni; j->sr_cap = nc;
    }
    TelSkillRead *sr = &j->skill_reads[j->sr_len++];
    sr->path = br_strdup_safe(path);
    sr->slug = br_strdup_safe(slug);
    sr->prefix = prefix ? br_strdup_safe(prefix) : NULL;
    sr->has_step = has_step;
    sr->step = step;
    sr->tool = br_strdup_safe(tool);
    sr->has_ts = has_ts;
    sr->ts = ts;
    sr->has_is_skill_flag = has_is_skill_flag;
    sr->is_skill_flag = is_skill_flag;
}

static void tel_push_pm(TelFileJob *j, const char *tok, size_t tlen, int has_ts, double ts) {
    if (j->pm_len == j->pm_cap) {
        size_t nc = j->pm_cap ? j->pm_cap * 2 : 16;
        TelPromptMention *ni = (TelPromptMention *)realloc(j->prompt_mentions, nc * sizeof(TelPromptMention));
        if (!ni) return;
        j->prompt_mentions = ni; j->pm_cap = nc;
    }
    char *low = br_strndup_safe(tok, tlen);
    if (!low) return;
    for (size_t i = 0; i < tlen; i++) low[i] = ascii_tolower((unsigned char)low[i]);
    j->prompt_mentions[j->pm_len].token = low;
    j->prompt_mentions[j->pm_len].has_ts = has_ts;
    j->prompt_mentions[j->pm_len].ts = ts;
    j->pm_len++;
}

static void tel_push_rw(TelFileJob *j, const char *wp, int64_t turn) {
    if (j->rw_len == j->rw_cap) {
        size_t nc = j->rw_cap ? j->rw_cap * 2 : 16;
        TelRepoWrite *ni = (TelRepoWrite *)realloc(j->repo_writes, nc * sizeof(TelRepoWrite));
        if (!ni) return;
        j->repo_writes = ni; j->rw_cap = nc;
    }
    j->repo_writes[j->rw_len].path = br_strdup_safe(wp);
    j->repo_writes[j->rw_len].turn = turn;
    j->rw_len++;
}

static void tel_upsert_wstat(TelFileJob *j, const char *wp, int64_t turn, int approx) {
    for (size_t i = 0; i < j->ws_len; i++) {
        if (strcmp(j->write_stats[i].path, wp) == 0) {
            j->write_stats[i].edit_count++;
            if (turn > j->write_stats[i].last_turn) j->write_stats[i].last_turn = turn;
            if (approx) j->write_stats[i].approx = 1;
            return;
        }
    }
    if (j->ws_len == j->ws_cap) {
        size_t nc = j->ws_cap ? j->ws_cap * 2 : 16;
        TelWriteStat *ni = (TelWriteStat *)realloc(j->write_stats, nc * sizeof(TelWriteStat));
        if (!ni) return;
        j->write_stats = ni; j->ws_cap = nc;
    }
    j->write_stats[j->ws_len].path = br_strdup_safe(wp);
    j->write_stats[j->ws_len].edit_count = 1;
    j->write_stats[j->ws_len].last_turn = turn;
    j->write_stats[j->ws_len].approx = approx ? 1 : 0;
    j->ws_len++;
}

/* Decode one UTF-8 codepoint at p..end; returns codepoint and advances *p. */
static uint32_t utf8_next_cp(const char **pp, const char *end) {
    const unsigned char *s = (const unsigned char *)(*pp);
    size_t rem = (size_t)(end - *pp);
    if (rem == 0) return 0;
    unsigned char c0 = s[0];
    if (c0 < 0x80) { (*pp)++; return c0; }
    if ((c0 & 0xE0) == 0xC0 && rem >= 2) {
        *pp += 2;
        return ((uint32_t)(c0 & 0x1F) << 6) | (uint32_t)(s[1] & 0x3F);
    }
    if ((c0 & 0xF0) == 0xE0 && rem >= 3) {
        *pp += 3;
        return ((uint32_t)(c0 & 0x0F) << 12) | ((uint32_t)(s[1] & 0x3F) << 6) | (uint32_t)(s[2] & 0x3F);
    }
    if ((c0 & 0xF8) == 0xF0 && rem >= 4) {
        *pp += 4;
        return ((uint32_t)(c0 & 0x07) << 18) | ((uint32_t)(s[1] & 0x3F) << 12) |
               ((uint32_t)(s[2] & 0x3F) << 6) | (uint32_t)(s[3] & 0x3F);
    }
    (*pp)++;
    return 0xFFFD;
}

/* Matches Python 3 Unicode \w for word-boundary checks after ASCII skill token. */
static int cp_is_py_word(uint32_t cp) {
    if (cp < 0x80) {
        return (cp >= 'A' && cp <= 'Z') || (cp >= 'a' && cp <= 'z') || (cp >= '0' && cp <= '9') || cp == '_';
    }
    /* CJK Unified Ideographs, Hiragana, Katakana, Hangul, Latin-1 letters, Cyrillic, Greek, etc. */
    if ((cp >= 0x4E00 && cp <= 0x9FFF) || (cp >= 0x3400 && cp <= 0x4DBF) ||
        (cp >= 0x3041 && cp <= 0x3096) || (cp >= 0x30A1 && cp <= 0x30FA) ||
        (cp >= 0xAC00 && cp <= 0xD7AF) || (cp >= 0x00C0 && cp <= 0x024F && cp != 0x00D7 && cp != 0x00F7) ||
        (cp >= 0x0370 && cp <= 0x052F)) {
        return 1;
    }
    /* CJK punctuation U+3000..U+303F, Fullwidth punctuation U+FF00..U+FF20 etc. are NOT word chars */
    if ((cp >= 0xFF10 && cp <= 0xFF19) || (cp >= 0xFF21 && cp <= 0xFF3A) || (cp >= 0xFF41 && cp <= 0xFF5A)) {
        return 1;
    }
    return 0;
}

static int cp_is_py_space(uint32_t cp) {
    if (cp < 0x80) return is_ascii_ws((unsigned char)cp) || cp == 0x1C || cp == 0x1D || cp == 0x1E || cp == 0x1F;
    return cp == 0x00A0 || cp == 0x1680 || (cp >= 0x2000 && cp <= 0x200A) ||
           cp == 0x2028 || cp == 0x2029 || cp == 0x202F || cp == 0x205F || cp == 0x3000;
}

/* Matches _extract_user_request_full(text) -> returns 1 if summary non-empty, writes fp_u (<=1200 codepoints). */
static int extract_user_req_fp(const char *s, size_t n, Buf *out_fp) {
    buf_clear(out_fp);
    if (!s || n == 0) return 0;
    const char *u1 = (const char *)memmem(s, n, "<USER_REQUEST>", 14);
    if (u1) {
        const char *inner = u1 + 14;
        size_t rem = (size_t)((s + n) - inner);
        const char *u2 = (const char *)memmem(inner, rem, "</USER_REQUEST>", 15);
        if (u2) {
            s = inner;
            n = (size_t)(u2 - inner);
        }
    }
    trim_ascii_ws(&s, &n);
    if (n == 0) return 0;

    /* Check if any line in body has a stripped non-empty line not starting with '<' */
    int has_summary = 0;
    size_t pos = 0;
    while (pos < n) {
        size_t lstart = pos;
        while (pos < n && s[pos] != '\n' && s[pos] != '\r') pos++;
        const char *ls = s + lstart;
        size_t ln = pos - lstart;
        trim_ascii_ws(&ls, &ln);
        if (ln > 0 && ls[0] != '<') {
            has_summary = 1;
            break;
        }
        if (pos < n && s[pos] == '\r' && pos + 1 < n && s[pos + 1] == '\n') pos += 2;
        else if (pos < n) pos++;
    }
    if (!has_summary) return 0;

    /* Slice first 1200 Unicode codepoints into out_fp */
    const char *p = s;
    const char *end = s + n;
    size_t cps = 0;
    while (p < end && cps < 1200) {
        const char *prev = p;
        (void)utf8_next_cp(&p, end);
        buf_append(out_fp, prev, (size_t)(p - prev));
        cps++;
    }
    return 1;
}

/* Matches _PROMPT_SKILL_TOKEN_RE: (?:^|[\s(])[@/]([A-Za-z0-9][A-Za-z0-9_.-]{1,63})\b(?![/\\]) */
static void scan_prompt_skill_tokens(TelFileJob *j, const char *s, size_t n, int has_ts, double ts) {
    const char *p = s;
    const char *end = s + n;
    int can_start = 1; /* at start of string or immediately after [\s(] */

    while (p < end) {
        if (can_start && (*p == '@' || *p == '/')) {
            const char *tstart = p + 1;
            if (tstart < end && ascii_is_alnum((unsigned char)*tstart)) {
                const char *q = tstart + 1;
                while (q < end && (size_t)(q - tstart) < 64) {
                    unsigned char c = (unsigned char)*q;
                    if (ascii_is_alnum(c) || c == '_' || c == '.' || c == '-') q++;
                    else break;
                }
                /* Greedy backtrack down to min length 2 until \b and (?![/\\]) hold */
                size_t matched_len = 0;
                for (size_t len = (size_t)(q - tstart); len >= 2; len--) {
                    const char *after = tstart + len;
                    if (after < end && (*after == '/' || *after == '\\')) continue;
                    unsigned char last_c = (unsigned char)tstart[len - 1];
                    int last_is_word = (ascii_is_alnum(last_c) || last_c == '_');
                    int next_is_word = 0;
                    if (after < end) {
                        const char *tmp = after;
                        uint32_t ncp = utf8_next_cp(&tmp, end);
                        next_is_word = cp_is_py_word(ncp);
                    }
                    if (last_is_word != next_is_word) {
                        matched_len = len;
                        break;
                    }
                }
                if (matched_len >= 2) {
                    tel_push_pm(j, tstart, matched_len, has_ts, ts);
                    p = tstart + matched_len;
                    can_start = 0;
                    continue;
                }
            }
        }
        const char *prev = p;
        uint32_t cp = utf8_next_cp(&p, end);
        can_start = (cp == '(' || cp_is_py_space(cp));
        (void)prev;
    }
}

/* Matches _CONNECTED_FOLDERS_RE: connected the following local folders[^:\n]*:\s*\[([^\]]+)\] */
static void scan_connected_folders(TelFileJob *j, const char *s, size_t n) {
    const char *p = s;
    const char *end = s + n;
    while (p < end) {
        const char *m = c_memcasemem(p, (size_t)(end - p), "connected the following local folders", 37);
        if (!m) break;
        const char *q = m + 37;
        while (q < end && *q != ':' && *q != '\n') q++;
        if (q >= end || *q != ':') { p = q; continue; }
        q++;
        while (q < end && is_ascii_ws((unsigned char)*q)) q++;
        if (q >= end || *q != '[') { p = q; continue; }
        q++;
        const char *rb = (const char *)memchr(q, ']', (size_t)(end - q));
        if (!rb) break;
        /* Split q..rb on ',' */
        const char *item = q;
        while (item < rb) {
            const char *comma = (const char *)memchr(item, ',', (size_t)(rb - item));
            const char *iend = comma ? comma : rb;
            const char *ts = item;
            size_t tn = (size_t)(iend - item);
            trim_ascii_ws(&ts, &tn);
            while (tn > 0 && (*ts == '\'' || *ts == '"')) { ts++; tn--; }
            while (tn > 0 && (ts[tn - 1] == '\'' || ts[tn - 1] == '"')) { tn--; }
            if (tn > 0 && ts[0] == '/' && !strvec_contains_exact(&j->ws_hints, ts, tn)) {
                strvec_push(&j->ws_hints, ts, tn);
            }
            item = comma ? (comma + 1) : rb;
        }
        p = rb + 1;
    }
}

static inline int is_pre_name_char(unsigned char c) {
    return ascii_is_alnum(c) || c == '_' || c == '.' || c == ':' || c == '-';
}

static inline int is_pre_pref_char(unsigned char c) {
    return ascii_is_alnum(c) || c == '_' || c == '.' || c == '-';
}

/* Matches _PREACTIVATED_BLOCK_RE + _PREACTIVATED_TOKEN_RE */
static void scan_preactivated_skills(TelFileJob *j, const char *s, size_t n, int64_t s_num, int has_ts, double ts) {
    const char *p = s;
    const char *end = s + n;
    while (p < end) {
        const char *o1 = c_memcasemem(p, (size_t)(end - p), "<preactivated_skills>", 21);
        const char *o2 = c_memcasemem(p, (size_t)(end - p), "<user_selected_skills>", 22);
        const char *open = NULL;
        size_t open_len = 0;
        if (o1 && (!o2 || o1 <= o2)) { open = o1; open_len = 21; }
        else if (o2) { open = o2; open_len = 22; }
        if (!open) break;

        const char *bstart = open + open_len;
        size_t rem = (size_t)(end - bstart);
        const char *c1 = c_memcasemem(bstart, rem, "</preactivated_skills>", 22);
        const char *c2 = c_memcasemem(bstart, rem, "</user_selected_skills>", 23);
        const char *close = NULL;
        size_t close_len = 0;
        if (c1 && (!c2 || c1 <= c2)) { close = c1; close_len = 22; }
        else if (c2) { close = c2; close_len = 23; }
        if (!close) break;

        /* Scan tokens inside bstart..close */
        const char *q = bstart;
        while (q < close) {
            /* Branch 2: ^[\s*-]*((?:user|system|plugin):[A-Za-z0-9_.-]+) */
            int at_line_start = (q == bstart || q[-1] == '\n');
            if (at_line_start) {
                const char *r = q;
                while (r < close && (is_ascii_ws((unsigned char)*r) || *r == '*' || *r == '-')) {
                    if (*r == '\n') break;
                    r++;
                }
                size_t rrem = (size_t)(close - r);
                size_t plen = 0;
                if (rrem > 5 && c_ascii_casecmp_n(r, "user:", 5) == 0) plen = 5;
                else if (rrem > 7 && c_ascii_casecmp_n(r, "system:", 7) == 0) plen = 7;
                else if (rrem > 7 && c_ascii_casecmp_n(r, "plugin:", 7) == 0) plen = 7;
                if (plen > 0 && r + plen < close && is_pre_pref_char((unsigned char)r[plen])) {
                    const char *te = r + plen;
                    while (te < close && is_pre_pref_char((unsigned char)*te)) te++;
                    /* Emit token r..te */
                    char pref[16];
                    size_t pn = plen - 1;
                    for (size_t i = 0; i < pn; i++) pref[i] = ascii_tolower((unsigned char)r[i]);
                    pref[pn] = '\0';
                    const char *c_psk = r + plen;
                    size_t cn = (size_t)(te - c_psk);
                    if (cn > 0) {
                        Buf sp, sl; buf_init(&sp); buf_init(&sl);
                        if (strcmp(pref, "system") == 0) buf_append_cstr(&sp, "builtin://");
                        buf_append(&sp, c_psk, cn);
                        buf_append_cstr(&sp, "/SKILL.md");
                        for (size_t i = 0; i < cn; i++) buf_push(&sl, ascii_tolower((unsigned char)c_psk[i]));
                        tel_push_sr(j, sp.data, sl.data, pref, 1, s_num, "preactivated", has_ts, ts, 1, 1);
                        buf_free(&sp); buf_free(&sl);
                    }
                    q = te;
                    continue;
                }
            }
            /* Branch 1: \bname\s*[:=]\s*["']?([A-Za-z0-9_.:-]+) */
            if ((size_t)(close - q) >= 5 && c_ascii_casecmp_n(q, "name", 4) == 0) {
                int prev_word = (q > bstart) && (ascii_is_alnum((unsigned char)q[-1]) || q[-1] == '_');
                if (!prev_word) {
                    const char *r = q + 4;
                    while (r < close && is_ascii_ws((unsigned char)*r)) r++;
                    if (r < close && (*r == ':' || *r == '=')) {
                        r++;
                        while (r < close && is_ascii_ws((unsigned char)*r)) r++;
                        if (r < close && (*r == '"' || *r == '\'')) r++;
                        if (r < close && is_pre_name_char((unsigned char)*r)) {
                            const char *te = r;
                            while (te < close && is_pre_name_char((unsigned char)*te)) te++;
                            const char *colon = (const char *)memchr(r, ':', (size_t)(te - r));
                            Buf pref_b, c_b, sp, sl;
                            buf_init(&pref_b); buf_init(&c_b); buf_init(&sp); buf_init(&sl);
                            if (colon) {
                                const char *ps = r; size_t pn = (size_t)(colon - r);
                                trim_ascii_ws(&ps, &pn);
                                for (size_t i = 0; i < pn; i++) buf_push(&pref_b, ascii_tolower((unsigned char)ps[i]));
                                const char *cs = colon + 1; size_t cn = (size_t)(te - cs);
                                trim_ascii_ws(&cs, &cn);
                                buf_append(&c_b, cs, cn);
                            } else {
                                const char *cs = r; size_t cn = (size_t)(te - r);
                                trim_ascii_ws(&cs, &cn);
                                buf_append(&c_b, cs, cn);
                            }
                            if (c_b.len > 0) {
                                const char *pstr = pref_b.data ? pref_b.data : "";
                                if (strcmp(pstr, "system") == 0) buf_append_cstr(&sp, "builtin://");
                                buf_append(&sp, c_b.data, c_b.len);
                                buf_append_cstr(&sp, "/SKILL.md");
                                for (size_t i = 0; i < c_b.len; i++) buf_push(&sl, ascii_tolower((unsigned char)c_b.data[i]));
                                tel_push_sr(j, sp.data, sl.data, pstr, 1, s_num, "preactivated", has_ts, ts, 1, 1);
                            }
                            buf_free(&pref_b); buf_free(&c_b); buf_free(&sp); buf_free(&sl);
                            q = te;
                            continue;
                        }
                    }
                }
            }
            q++;
        }
        p = close + close_len;
    }
}

static int is_write_tool(const char *tname) {
    return strcmp(tname, "write_file") == 0 ||
           strcmp(tname, "edit_file") == 0 ||
           strcmp(tname, "write_to_file") == 0 ||
           strcmp(tname, "replace_file_content") == 0 ||
           strcmp(tname, "multi_replace_file_content") == 0;
}

static int is_skill_read_tool(const char *tname) {
    return strcmp(tname, "read_file") == 0 ||
           strcmp(tname, "view_file") == 0 ||
           strcmp(tname, "view_file_outline") == 0 ||
           strcmp(tname, "load_file") == 0;
}

static int extract_mcp_server(const char *tname, Buf *out) {
    buf_clear(out);
    if (strncmp(tname, "mcp__", 5) == 0) {
        const char *s = tname + 5;
        const char *sep = strstr(s, "__");
        size_t n = sep ? (size_t)(sep - s) : strlen(s);
        trim_ascii_ws(&s, &n);
        if (n > 0) {
            for (size_t i = 0; i < n; i++) buf_push(out, ascii_tolower((unsigned char)s[i]));
            return 1;
        }
        return 0;
    }
    if (strncmp(tname, "mcp_", 4) == 0) {
        const char *s = tname + 4;
        const char *sep = strchr(s, '_');
        size_t n = sep ? (size_t)(sep - s) : strlen(s);
        trim_ascii_ws(&s, &n);
        if (n > 0) {
            for (size_t i = 0; i < n; i++) buf_push(out, ascii_tolower((unsigned char)s[i]));
            return 1;
        }
        return 0;
    }
    return 0;
}

static int str_ends_with_ci(const char *s, size_t n, const char *suf) {
    size_t sn = strlen(suf);
    return n >= sn && c_ascii_casecmp_n(s + n - sn, suf, sn) == 0;
}

static void process_one_transcript_lite(TelFileJob *job) {
    MappedFile mf;
    if (map_file_ro(job->path, &mf) != 0) {
        job->missing = 1;
        return;
    }

    TelEvent *events = NULL;
    size_t n_events = 0, cap_events = 0;
    HydratedStep *trunc_steps = NULL;
    size_t n_trunc = 0, cap_trunc = 0;

    Buf kbuf, vbuf, tmp_content, tmp_error, tmp_last_u, tmp_user_m;
    buf_init(&kbuf); buf_init(&vbuf); buf_init(&tmp_content); buf_init(&tmp_error);
    buf_init(&tmp_last_u); buf_init(&tmp_user_m);

    size_t pos = 0;
    while (pos < mf.size) {
        size_t lstart = pos;
        while (pos < mf.size && mf.data[pos] != '\n' && mf.data[pos] != '\r') pos++;
        size_t lcontent_end = pos;
        if (pos < mf.size) {
            if (mf.data[pos] == '\r' && pos + 1 < mf.size && mf.data[pos + 1] == '\n') pos += 2;
            else pos++;
        }
        size_t raw_line_len = lcontent_end - lstart + (pos > lcontent_end ? 1 : 0);
        const char *line = mf.data + lstart;
        size_t llen = lcontent_end - lstart;

        /* Skip empty/whitespace-only lines or lines exceeding MAX_TRANSCRIPT_LINE_BYTES chars */
        const char *ts = line;
        size_t tn = llen;
        trim_ascii_ws(&ts, &tn);
        if (tn == 0) continue;
        if (raw_line_len > BR_MAX_TRANSCRIPT_LINE_CHARS) {
            if (utf8_char_len_replace(line, pos - lstart) > BR_MAX_TRANSCRIPT_LINE_CHARS) continue;
        }
        if (ts[0] != '{') continue;

        const char *p = js_skip_ws(ts + 1, ts + tn);
        const char *end = ts + tn;

        TelEvent ev;
        memset(&ev, 0, sizeof(ev));
        strvec_init(&ev.workspace_paths);
        tel_cvec_init(&ev.calls);

        buf_clear(&tmp_content); buf_clear(&tmp_error);
        buf_clear(&tmp_last_u); buf_clear(&tmp_user_m);
        int has_content = 0, has_error = 0;
        int got_cwd = 0; /* 2=Cwd, 1=cwd */
        int valid = 1;

        if (p < end && *p != '}') {
            for (;;) {
                const char *k = NULL; size_t klen = 0;
                p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_REPLACE);
                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end || *p != ':') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);

                if (js_key_eq(k, klen, "step_index")) {
                    int strict_int = 0;
                    p = js_parse_int_like(p, end, &ev.step_index, &strict_int, JS_UTF8_REPLACE);
                    if (p && strict_int) ev.has_valid_si = 1;
                } else if (js_key_eq(k, klen, "created_at") && p < end && *p == '"') {
                    buf_clear(&vbuf);
                    p = js_parse_string(p, end, &vbuf, JS_UTF8_REPLACE);
                    if (p && vbuf.len > 0) { free(ev.created_at); ev.created_at = br_strndup_safe(vbuf.data, vbuf.len); }
                } else if (js_key_eq(k, klen, "type") && p < end && *p == '"') {
                    buf_clear(&vbuf);
                    p = js_parse_string(p, end, &vbuf, JS_UTF8_REPLACE);
                    if (p) { free(ev.ev_type); ev.ev_type = br_strndup_safe(vbuf.data ? vbuf.data : "", vbuf.len); }
                } else if (js_key_eq(k, klen, "workspacePaths") && p < end && *p == '[') {
                    p = js_skip_ws(p + 1, end);
                    if (p < end && *p == ']') {
                        p++;
                    } else {
                        for (;;) {
                            p = js_skip_ws(p, end);
                            if (p < end && *p == '"') {
                                buf_clear(&vbuf);
                                p = js_parse_string(p, end, &vbuf, JS_UTF8_REPLACE);
                                if (!p) break;
                                if (vbuf.len > 0) strvec_push(&ev.workspace_paths, vbuf.data, vbuf.len);
                            } else {
                                p = js_skip_value(p, end, 2);
                                if (!p) break;
                            }
                            p = js_skip_ws(p, end);
                            if (p >= end) { p = NULL; break; }
                            if (*p == ']') { p++; break; }
                            if (*p != ',') { p = NULL; break; }
                            p++;
                        }
                    }
                } else if (js_key_eq(k, klen, "Cwd")) {
                    p = js_parse_tel_arg_val(p, end, &vbuf, NULL, NULL, JS_UTF8_REPLACE);
                    if (p && vbuf.len > 0) { free(ev.cwd); ev.cwd = br_strndup_safe(vbuf.data, vbuf.len); got_cwd = 2; }
                } else if (js_key_eq(k, klen, "cwd")) {
                    p = js_parse_tel_arg_val(p, end, &vbuf, NULL, NULL, JS_UTF8_REPLACE);
                    if (p && vbuf.len > 0 && got_cwd < 2) { free(ev.cwd); ev.cwd = br_strndup_safe(vbuf.data, vbuf.len); got_cwd = 1; }
                } else if (js_key_eq(k, klen, "truncated_fields") && p < end && *p == '[') {
                    p = js_skip_ws(p + 1, end);
                    if (p < end && *p == ']') {
                        p++;
                    } else {
                        for (;;) {
                            p = js_skip_ws(p, end);
                            if (p < end && *p == '"') {
                                buf_clear(&vbuf);
                                p = js_parse_string(p, end, &vbuf, JS_UTF8_REPLACE);
                                if (!p) break;
                                if (vbuf.len == 10 && memcmp(vbuf.data, "tool_calls", 10) == 0) {
                                    ev.trunc_tool_calls = 1;
                                }
                            } else {
                                p = js_skip_value(p, end, 2);
                                if (!p) break;
                            }
                            p = js_skip_ws(p, end);
                            if (p >= end) { p = NULL; break; }
                            if (*p == ']') { p++; break; }
                            if (*p != ',') { p = NULL; break; }
                            p++;
                        }
                    }
                } else if (js_key_eq(k, klen, "tool_calls") && p < end && *p == '[') {
                    p = parse_tel_tool_calls_list(p, end, &ev.calls, &kbuf, &vbuf, JS_UTF8_REPLACE);
                } else if (js_key_eq(k, klen, "toolCall") && p < end && *p == '{') {
                    if (ev.has_legacy_tc) { tel_tc_free(&ev.legacy_tc); memset(&ev.legacy_tc, 0, sizeof(ev.legacy_tc)); }
                    strvec_init(&ev.legacy_tc.skill_names);
                    p = parse_tel_one_tool_call(p, end, &ev.legacy_tc, &kbuf, &vbuf, JS_UTF8_REPLACE);
                    if (p && ev.legacy_tc.name && ev.legacy_tc.name[0]) {
                        ev.has_legacy_tc = 1;
                    } else {
                        tel_tc_free(&ev.legacy_tc);
                        memset(&ev.legacy_tc, 0, sizeof(ev.legacy_tc));
                        ev.has_legacy_tc = 0;
                    }
                } else if (js_key_eq(k, klen, "content") && p < end && *p == '"') {
                    /* Fast skip giant GENERIC/PLANNER content strings unless they contain telemetry triggers! */
                    const char *str_start = p;
                    const char *str_end = js_skip_string(p, end);
                    if (!str_end) { valid = 0; break; }
                    size_t raw_len = (size_t)(str_end - str_start);
                    int is_u_in = (ev.ev_type && strcmp(ev.ev_type, "USER_INPUT") == 0);
                    int need_decode = is_u_in || (!ev.ev_type && memmem(ts, tn < 256 ? tn : 256, "\"USER_INPUT\"", 12) != NULL);
                    if (!need_decode && raw_len > 22) {
                        if (memmem(str_start, raw_len, "connected the following local folders", 37) != NULL) {
                            need_decode = 1;
                        } else if (has_skills_tag_ci(str_start, raw_len)) {
                            need_decode = 1;
                        }
                    }
                    if (need_decode && raw_len > 2) {
                        buf_clear(&tmp_content);
                        p = js_parse_string(str_start, end, &tmp_content, JS_UTF8_REPLACE);
                        if (tmp_content.len > 0) has_content = 1;
                    } else {
                        if (raw_len > 2) has_content = 1; /* non-empty content overrides error even if skipped */
                        p = str_end;
                    }
                } else if (js_key_eq(k, klen, "error") && p < end && *p == '"') {
                    const char *str_start = p;
                    const char *str_end = js_skip_string(p, end);
                    if (!str_end) { valid = 0; break; }
                    size_t raw_len = (size_t)(str_end - str_start);
                    int need_decode = 0;
                    if (!has_content && raw_len > 22) {
                        if (memmem(str_start, raw_len, "connected the following local folders", 37) != NULL) {
                            need_decode = 1;
                        } else if (has_skills_tag_ci(str_start, raw_len)) {
                            need_decode = 1;
                        }
                    }
                    if (need_decode && raw_len > 2) {
                        buf_clear(&tmp_error);
                        p = js_parse_string(str_start, end, &tmp_error, JS_UTF8_REPLACE);
                        if (tmp_error.len > 0) has_error = 1;
                    } else {
                        p = str_end;
                    }
                } else if (js_key_eq(k, klen, "lastUserInput") && p < end && *p == '"') {
                    buf_clear(&tmp_last_u);
                    p = js_parse_string(p, end, &tmp_last_u, JS_UTF8_REPLACE);
                } else if (js_key_eq(k, klen, "userMessage") && p < end && *p == '"') {
                    buf_clear(&tmp_user_m);
                    p = js_parse_string(p, end, &tmp_user_m, JS_UTF8_REPLACE);
                } else {
                    p = js_skip_value(p, end, 1);
                }

                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end) { valid = 0; break; }
                if (*p == '}') { p++; break; }
                if (*p != ',') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);
            }
        } else if (p < end && *p == '}') {
            p++;
        } else {
            valid = 0;
        }
        if (!valid || js_skip_ws(p, end) != end) {
            tel_ev_free(&ev);
            continue;
        }

        /* Retain ev_content only if non-empty and relevant */
        Buf *chosen_c = (has_content && tmp_content.len > 0) ? &tmp_content :
                        ((!has_content && has_error && tmp_error.len > 0) ? &tmp_error : NULL);
        if (chosen_c && chosen_c->len > 0) {
            int is_ui = (ev.ev_type && strcmp(ev.ev_type, "USER_INPUT") == 0);
            int keep = is_ui ||
                (memmem(chosen_c->data, chosen_c->len, "connected the following local folders", 37) != NULL) ||
                (c_memcasemem(chosen_c->data, chosen_c->len, "<preactivated_skills>", 21) != NULL) ||
                (c_memcasemem(chosen_c->data, chosen_c->len, "<user_selected_skills>", 22) != NULL);
            if (keep) {
                ev.ev_content = br_strndup_safe(chosen_c->data, chosen_c->len);
            }
        }
        /* Retain lastUserInput or userMessage */
        Buf *chosen_u = (tmp_last_u.len > 0) ? &tmp_last_u : (tmp_user_m.len > 0 ? &tmp_user_m : NULL);
        if (chosen_u) {
            const char *us = chosen_u->data; size_t un = chosen_u->len;
            trim_ascii_ws(&us, &un);
            if (un >= 2) {
                ev.user_fallback_in = br_strndup_safe(chosen_u->data, chosen_u->len);
            }
        }

        if (ev.trunc_tool_calls && ev.has_valid_si) {
            if (!find_hstep(trunc_steps, n_trunc, ev.step_index)) {
                if (n_trunc == cap_trunc) {
                    size_t nc = cap_trunc ? cap_trunc * 2 : 16;
                    HydratedStep *nt = (HydratedStep *)realloc(trunc_steps, nc * sizeof(HydratedStep));
                    if (nt) { trunc_steps = nt; cap_trunc = nc; }
                }
                if (n_trunc < cap_trunc) {
                    HydratedStep *hs = &trunc_steps[n_trunc++];
                    memset(hs, 0, sizeof(*hs));
                    hs->step_index = ev.step_index;
                    tel_cvec_init(&hs->calls);
                }
            }
        }

        /* Skip pure no-op events that have valid step_index and carry zero telemetry signals */
        if (ev.has_valid_si && !ev.trunc_tool_calls && ev.calls.len == 0 && !ev.has_legacy_tc &&
            ev.workspace_paths.len == 0 && !ev.cwd && !ev.ev_content && !ev.user_fallback_in) {
            tel_ev_free(&ev);
            continue;
        }

        if (n_events == cap_events) {
            size_t nc = cap_events ? cap_events * 2 : 64;
            TelEvent *ne = (TelEvent *)realloc(events, nc * sizeof(TelEvent));
            if (!ne) { tel_ev_free(&ev); break; }
            events = ne;
            cap_events = nc;
        }
        events[n_events++] = ev;
    }

    unmap_file_ro(&mf);
    buf_free(&kbuf); buf_free(&vbuf); buf_free(&tmp_content); buf_free(&tmp_error);
    buf_free(&tmp_last_u); buf_free(&tmp_user_m);

    /* Step 2: Hydrate truncated tool_calls from sibling transcript_full.jsonl */
    if (n_trunc > 0) {
        int full_io_err = 0;
        if (hydrate_from_full_jsonl(job->path, trunc_steps, n_trunc, &full_io_err)) {
            job->approx = 1;
        }
        if (full_io_err) job->io_error = 1;
        for (size_t i = 0; i < n_events; i++) {
            TelEvent *ev = &events[i];
            if (ev->trunc_tool_calls && ev->has_valid_si) {
                HydratedStep *hs = find_hstep(trunc_steps, n_trunc, ev->step_index);
                if (hs) {
                    if (hs->hydrated) {
                        tel_cvec_free(&ev->calls);
                        /* Transfer or mark reference? Note: multiple events can rarely share step_index;
                         * keep pointer by borrowing below if needed, or just clone pointers! */
                        for (size_t ci = 0; ci < hs->calls.len; ci++) {
                            TelToolCall *dst = tel_cvec_push(&ev->calls);
                            TelToolCall *src = &hs->calls.items[ci];
                            if (!dst) break;
                            dst->name = src->name ? br_strdup_safe(src->name) : NULL;
                            dst->server_name = src->server_name ? br_strdup_safe(src->server_name) : NULL;
                            dst->cwd = src->cwd ? br_strdup_safe(src->cwd) : NULL;
                            for (int pi = 0; pi < 7; pi++)
                                dst->pk_vals[pi] = src->pk_vals[pi] ? br_strdup_safe(src->pk_vals[pi]) : NULL;
                            dst->file_val = src->file_val ? br_strdup_safe(src->file_val) : NULL;
                            dst->file_path = src->file_path ? br_strdup_safe(src->file_path) : NULL;
                            dst->is_skill_file = src->is_skill_file;
                            for (size_t si = 0; si < src->skill_names.len; si++)
                                strvec_push(&dst->skill_names, src->skill_names.items[si], strlen(src->skill_names.items[si]));
                            dst->arg_name = src->arg_name ? br_strdup_safe(src->arg_name) : NULL;
                            dst->arg_sk_name = src->arg_sk_name ? br_strdup_safe(src->arg_sk_name) : NULL;
                        }
                    } else if (hs->approx) {
                        ev->approx_tool_calls = 1;
                    }
                }
            }
        }
    }
    for (size_t i = 0; i < n_trunc; i++) tel_cvec_free(&trunc_steps[i].calls);
    free(trunc_steps);

    /* Step 3: Exact _parse_transcript_lite_events state machine */
    int64_t turn_count = 0;
    int64_t cur_turn_idx = 0;
    int64_t auto_seq = 0;
    Buf fp_u, mcp_b, low_b;
    buf_init(&fp_u); buf_init(&mcp_b); buf_init(&low_b);

    for (size_t ei = 0; ei < n_events; ei++) {
        TelEvent *ev = &events[ei];
        int64_t s_num = ev->has_valid_si ? ev->step_index : auto_seq++;

        int ev_ts_loaded = 0, has_ev_ts = 0;
        double ev_ts_val = 0.0;
        #define ENSURE_EV_TS() do { \
            if (!ev_ts_loaded) { \
                ev_ts_loaded = 1; \
                if (ev->created_at && parse_iso_timestamp_str(ev->created_at, strlen(ev->created_at), &ev_ts_val)) \
                    has_ev_ts = 1; \
            } \
        } while (0)

        for (size_t wi = 0; wi < ev->workspace_paths.len; wi++) {
            const char *wp = ev->workspace_paths.items[wi];
            size_t wl = strlen(wp);
            if (wl > 0 && !strvec_contains_exact(&job->ws_hints, wp, wl)) {
                strvec_push(&job->ws_hints, wp, wl);
            }
        }
        if (ev->cwd && ev->cwd[0] == '/') {
            size_t cl = strlen(ev->cwd);
            if (!strvec_contains_exact(&job->ws_hints, ev->cwd, cl)) {
                strvec_push(&job->ws_hints, ev->cwd, cl);
            }
        }

        const char *ev_c = ev->ev_content ? ev->ev_content : "";
        size_t ev_clen = ev->ev_content ? strlen(ev->ev_content) : 0;

        if (ev_clen > 0 && memmem(ev_c, ev_clen, "connected the following local folders", 37) != NULL) {
            scan_connected_folders(job, ev_c, ev_clen);
        }

        if (ev->ev_type && strcmp(ev->ev_type, "USER_INPUT") == 0) {
            int has_req = (ev_clen > 0 && memmem(ev_c, ev_clen, "<USER_REQUEST>", 14) != NULL);
            int has_sys = (ev_clen > 0 && memmem(ev_c, ev_clen, "<SYSTEM_MESSAGE>", 16) != NULL);
            if (!(has_sys && !has_req)) {
                if (extract_user_req_fp(ev_c, ev_clen, &fp_u)) {
                    ENSURE_EV_TS();
                    scan_prompt_skill_tokens(job, fp_u.data, fp_u.len, has_ev_ts, ev_ts_val);
                    if (!job->is_child) {
                        turn_count++;
                        cur_turn_idx = turn_count;
                    }
                }
            }
        } else if (ev->user_fallback_in) {
            if (extract_user_req_fp(ev->user_fallback_in, strlen(ev->user_fallback_in), &fp_u)) {
                ENSURE_EV_TS();
                scan_prompt_skill_tokens(job, fp_u.data, fp_u.len, has_ev_ts, ev_ts_val);
                if (!job->is_child && cur_turn_idx == 0) {
                    turn_count++;
                    cur_turn_idx = turn_count;
                }
            }
        }

        size_t total_calls = ev->calls.len + (ev->has_legacy_tc ? 1 : 0);
        if (total_calls > 0 && !job->is_child && cur_turn_idx == 0) {
            turn_count++;
            cur_turn_idx = turn_count;
        }

        if (ev_clen > 0 && memchr(ev_c, '<', ev_clen) != NULL && has_skills_tag_ci(ev_c, ev_clen)) {
            ENSURE_EV_TS();
            scan_preactivated_skills(job, ev_c, ev_clen, s_num, has_ev_ts, ev_ts_val);
        }

        for (size_t ci = 0; ci < total_calls; ci++) {
            TelToolCall *tc = (ci < ev->calls.len) ? &ev->calls.items[ci] : &ev->legacy_tc;
            const char *raw_tn = tc->name ? tc->name : "";
            const char *colon = strchr(raw_tn, ':');
            if (colon) {
                const char *ps = raw_tn; size_t pn = (size_t)(colon - raw_tn);
                trim_ascii_ws(&ps, &pn);
                if (pn > 0) {
                    buf_clear(&low_b);
                    for (size_t i = 0; i < pn; i++) buf_push(&low_b, ascii_tolower((unsigned char)ps[i]));
                    if (strcmp(low_b.data, "client") != 0 &&
                        strcmp(low_b.data, "default_api") != 0 &&
                        strcmp(low_b.data, "system") != 0) {
                        scvec_inc(&job->tool_prefixes, low_b.data, low_b.len);
                    }
                }
            }
            const char *tname = raw_tn;
            if (strncmp(raw_tn, "client:", 7) == 0) tname = raw_tn + 7;
            else if (strncmp(raw_tn, "default_api:", 12) == 0) tname = raw_tn + 12;

            if (extract_mcp_server(tname, &mcp_b)) {
                if (!strvec_contains_exact(&job->mcp_invocations, mcp_b.data, mcp_b.len))
                    strvec_push(&job->mcp_invocations, mcp_b.data, mcp_b.len);
                scvec_inc(&job->mcp_counts, mcp_b.data, mcp_b.len);
            } else if (strcmp(tname, "execute_mcp") == 0 && tc->server_name) {
                const char *ss = tc->server_name; size_t sn = strlen(ss);
                trim_ascii_ws(&ss, &sn);
                if (sn > 0) {
                    buf_clear(&low_b);
                    for (size_t i = 0; i < sn; i++) buf_push(&low_b, ascii_tolower((unsigned char)ss[i]));
                    if (!strvec_contains_exact(&job->mcp_invocations, low_b.data, low_b.len))
                        strvec_push(&job->mcp_invocations, low_b.data, low_b.len);
                    scvec_inc(&job->mcp_counts, low_b.data, low_b.len);
                }
            }

            if (tc->cwd && tc->cwd[0] == '/') {
                size_t cl = strlen(tc->cwd);
                if (!strvec_contains_exact(&job->ws_hints, tc->cwd, cl))
                    strvec_push(&job->ws_hints, tc->cwd, cl);
            }

            /* toolPathHints (max 16) */
            if (job->tp_hints.len < 16) {
                for (int pi = 0; pi < 7; pi++) {
                    if (!tc->pk_vals[pi]) continue;
                    const char *tpv = tc->pk_vals[pi]; size_t tplen = strlen(tpv);
                    trim_ascii_ws(&tpv, &tplen);
                    if (tplen == 0 || tpv[0] != '/') continue;
                    buf_clear(&low_b);
                    for (size_t i = 0; i < tplen; i++) {
                        char c = tpv[i] == '\\' ? '/' : ascii_tolower((unsigned char)tpv[i]);
                        buf_push(&low_b, c);
                    }
                    if (strstr(low_b.data, "/.gemini/antigravity/brain/") ||
                        strstr(low_b.data, "/.gemini/tasks/") ||
                        strstr(low_b.data, "/.agents/") ||
                        strstr(low_b.data, "/.claude/") ||
                        strstr(low_b.data, "/.codex/") ||
                        str_ends_with_ci(low_b.data, low_b.len, "/skill.md") ||
                        str_ends_with_ci(low_b.data, low_b.len, "/gemini.md")) {
                        continue;
                    }
                    if (!strvec_contains_exact(&job->tp_hints, tpv, tplen)) {
                        strvec_push(&job->tp_hints, tpv, tplen);
                        /* Note: Python does NOT break out of pk loop when tp_hints reaches 16 inside the same call!
                         * Wait: Python checks `if len(tp_hints) < 16:` OUTSIDE `for pk in (...)`! */
                    }
                }
            }

            /* repoWrites & writeStats */
            if (is_write_tool(tname)) {
                /* Priority: Path(5), TargetFile(4), AbsolutePath(3), path(6) */
                const char *wp = tc->pk_vals[5] ? tc->pk_vals[5] :
                                 (tc->pk_vals[4] ? tc->pk_vals[4] :
                                  (tc->pk_vals[3] ? tc->pk_vals[3] : tc->pk_vals[6]));
                if (wp && wp[0]) {
                    buf_clear(&low_b);
                    for (size_t i = 0; wp[i]; i++) {
                        char c = wp[i] == '\\' ? '/' : ascii_tolower((unsigned char)wp[i]);
                        buf_push(&low_b, c);
                    }
                    int has_brain = (strstr(low_b.data, "/brain/") != NULL);
                    int has_ag_brain = (strstr(low_b.data, "/.gemini/antigravity/brain/") != NULL);
                    int is_scratch = has_brain && (strstr(low_b.data, "/scratch/") != NULL);
                    if ((!has_brain && !has_ag_brain) || is_scratch) {
                        int64_t wt_i = cur_turn_idx > 0 ? cur_turn_idx : (turn_count > 1 ? turn_count : 1);
                        if (!is_scratch) tel_push_rw(job, wp, wt_i);
                        tel_upsert_wstat(job, wp, wt_i, ev->approx_tool_calls);
                    }
                }
            }

            /* skillReads */
            if (is_skill_read_tool(tname)) {
                /* Priority: Path(5), AbsolutePath(3), File, file_path, path(6) */
                const char *fp = tc->pk_vals[5] ? tc->pk_vals[5] :
                                 (tc->pk_vals[3] ? tc->pk_vals[3] :
                                  (tc->file_val ? tc->file_val :
                                   (tc->file_path ? tc->file_path : tc->pk_vals[6])));
                if (fp && fp[0]) {
                    size_t fplen = strlen(fp);
                    int ends_sk = (fplen >= 9 && (memcmp(fp + fplen - 9, "/SKILL.md", 9) == 0 ||
                                                  memcmp(fp + fplen - 9, "\\SKILL.md", 9) == 0));
                    if (ends_sk || tc->is_skill_file) {
                        /* sk_slug = Path(fp.replace("\\", "/")).parent.name or Path(fp).stem */
                        buf_clear(&low_b);
                        for (size_t i = 0; i < fplen; i++) buf_push(&low_b, fp[i] == '\\' ? '/' : fp[i]);
                        /* Strip trailing slashes */
                        while (low_b.len > 1 && low_b.data[low_b.len - 1] == '/') low_b.len--;
                        low_b.data[low_b.len] = '\0';
                        char *last_sl = strrchr(low_b.data, '/');
                        Buf slug_b; buf_init(&slug_b);
                        if (last_sl && last_sl > low_b.data) {
                            *last_sl = '\0';
                            char *prev_sl = strrchr(low_b.data, '/');
                            const char *pname = prev_sl ? (prev_sl + 1) : low_b.data;
                            if (*pname) {
                                for (size_t i = 0; pname[i]; i++) buf_push(&slug_b, ascii_tolower((unsigned char)pname[i]));
                            }
                        }
                        if (slug_b.len == 0) {
                            /* Fallback to stem */
                            const char *bn = strrchr(fp, '/');
                            const char *bn2 = strrchr(fp, '\\');
                            if (bn2 && (!bn || bn2 > bn)) bn = bn2;
                            const char *base = bn ? bn + 1 : fp;
                            const char *dot = strrchr(base, '.');
                            size_t slen = (dot && dot > base) ? (size_t)(dot - base) : strlen(base);
                            for (size_t i = 0; i < slen; i++) buf_push(&slug_b, ascii_tolower((unsigned char)base[i]));
                        }
                        ENSURE_EV_TS();
                        tel_push_sr(job, fp, slug_b.data ? slug_b.data : "", NULL,
                                    ev->has_valid_si, ev->step_index, tname, has_ev_ts, ev_ts_val,
                                    1, tc->is_skill_file ? 1 : 0);
                        buf_free(&slug_b);
                    }
                }
            } else if (strcmp(tname, "lookup_skills") == 0 || strcmp(tname, "get_skill_resources") == 0) {
                StrVec items; strvec_init(&items);
                if (strcmp(tname, "lookup_skills") == 0) {
                    for (size_t i = 0; i < tc->skill_names.len; i++)
                        strvec_push(&items, tc->skill_names.items[i], strlen(tc->skill_names.items[i]));
                } else {
                    const char *nm = tc->arg_name ? tc->arg_name : tc->arg_sk_name;
                    if (nm && nm[0]) strvec_push(&items, nm, strlen(nm));
                }
                for (size_t i = 0; i < items.len; i++) {
                    const char *r_sk = items.items[i]; size_t rn = strlen(r_sk);
                    trim_ascii_ws(&r_sk, &rn);
                    if (rn == 0) continue;
                    const char *col = (const char *)memchr(r_sk, ':', rn);
                    Buf pref_b, clean_b, sp, sl;
                    buf_init(&pref_b); buf_init(&clean_b); buf_init(&sp); buf_init(&sl);
                    if (col) {
                        const char *ps = r_sk; size_t pn = (size_t)(col - r_sk);
                        trim_ascii_ws(&ps, &pn);
                        for (size_t k = 0; k < pn; k++) buf_push(&pref_b, ascii_tolower((unsigned char)ps[k]));
                        const char *cs = col + 1; size_t cn = (size_t)((r_sk + rn) - cs);
                        trim_ascii_ws(&cs, &cn);
                        buf_append(&clean_b, cs, cn);
                    } else {
                        buf_append(&clean_b, r_sk, rn);
                    }
                    if (clean_b.len > 0) {
                        const char *pstr = pref_b.data ? pref_b.data : "";
                        if (strcmp(pstr, "system") == 0) buf_append_cstr(&sp, "builtin://");
                        buf_append(&sp, clean_b.data, clean_b.len);
                        buf_append_cstr(&sp, "/SKILL.md");
                        for (size_t k = 0; k < clean_b.len; k++) buf_push(&sl, ascii_tolower((unsigned char)clean_b.data[k]));
                        ENSURE_EV_TS();
                        tel_push_sr(job, sp.data, sl.data, pstr,
                                    ev->has_valid_si, ev->step_index, tname, has_ev_ts, ev_ts_val,
                                    0, 0);
                    }
                    buf_free(&pref_b); buf_free(&clean_b); buf_free(&sp); buf_free(&sl);
                }
                strvec_free(&items);
            }
        }
        #undef ENSURE_EV_TS
    }

    buf_free(&fp_u); buf_free(&mcp_b); buf_free(&low_b);
    for (size_t i = 0; i < n_events; i++) tel_ev_free(&events[i]);
    free(events);
}

static int cstr_cmp_ptr(const void *a, const void *b) {
    return strcmp(*(const char *const *)a, *(const char *const *)b);
}

static void tel_work_fn(size_t idx, void *ctx, SlrArena *arena) {
    (void)arena;
    TelFileJob *jobs = (TelFileJob *)ctx;
    process_one_transcript_lite(&jobs[idx]);
}

BR_EXPORT int br_scan_transcripts_lite(const char *paths_json, int max_threads, char **out_json) {
    if (!paths_json || !out_json) return -1;
    *out_json = NULL;

    const char *p = paths_json;
    const char *end = paths_json + strlen(paths_json);
    p = js_skip_ws(p, end);
    if (p >= end || *p != '[') return -1;
    p = js_skip_ws(p + 1, end);

    TelFileJob *jobs = NULL;
    size_t n_jobs = 0, cap_jobs = 0;
    Buf kbuf, vbuf;
    buf_init(&kbuf); buf_init(&vbuf);

    if (p < end && *p != ']') {
        for (;;) {
            p = js_skip_ws(p, end);
            if (p >= end) goto err_parse;
            if (n_jobs == cap_jobs) {
                size_t nc = cap_jobs ? cap_jobs * 2 : 64;
                TelFileJob *nj = (TelFileJob *)realloc(jobs, nc * sizeof(TelFileJob));
                if (!nj) goto err_parse;
                jobs = nj; cap_jobs = nc;
            }
            TelFileJob *j = &jobs[n_jobs++];
            memset(j, 0, sizeof(*j));
            strvec_init(&j->ws_hints);
            strvec_init(&j->tp_hints);
            strvec_init(&j->mcp_invocations);

            if (*p == '"') {
                buf_clear(&vbuf);
                p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                if (!p) goto err_parse;
                j->path = br_strndup_safe(vbuf.data, vbuf.len);
            } else if (*p == '{') {
                p = js_skip_ws(p + 1, end);
                if (p < end && *p != '}') {
                    for (;;) {
                        const char *k = NULL; size_t klen = 0;
                        p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_STRICT);
                        if (!p) goto err_parse;
                        p = js_skip_ws(p, end);
                        if (p >= end || *p != ':') goto err_parse;
                        p = js_skip_ws(p + 1, end);
                        if (js_key_eq(k, klen, "path") && p < end && *p == '"') {
                            buf_clear(&vbuf);
                            p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                            if (p) j->path = br_strndup_safe(vbuf.data, vbuf.len);
                        } else if (js_key_eq(k, klen, "is_child")) {
                            p = js_parse_truthy(p, end, &j->is_child, JS_UTF8_STRICT);
                        } else {
                            p = js_skip_value(p, end, 1);
                        }
                        if (!p) goto err_parse;
                        p = js_skip_ws(p, end);
                        if (p >= end) goto err_parse;
                        if (*p == '}') { p++; break; }
                        if (*p != ',') goto err_parse;
                        p = js_skip_ws(p + 1, end);
                    }
                } else if (p < end && *p == '}') {
                    p++;
                } else {
                    goto err_parse;
                }
            } else {
                goto err_parse;
            }
            if (!j->path) j->path = br_strdup_safe("");

            p = js_skip_ws(p, end);
            if (p >= end) goto err_parse;
            if (*p == ']') { p++; break; }
            if (*p != ',') goto err_parse;
            p++;
        }
    }
    buf_free(&kbuf); buf_free(&vbuf);

    run_parallel(n_jobs, max_threads, tel_work_fn, jobs);

    /* Serialize exact _serialize_transcript_tel compatible JSON array */
    Buf out;
    buf_init(&out);
    buf_reserve(&out, n_jobs * 512 + 64);
    buf_push(&out, '[');
    for (size_t i = 0; i < n_jobs; i++) {
        TelFileJob *j = &jobs[i];
        if (i > 0) buf_push(&out, ',');
        if (j->missing) {
            buf_append_cstr(&out, "{\"missing\":true}");
            continue;
        }
        buf_append_cstr(&out, "{\"ioError\":");
        buf_append_cstr(&out, j->io_error ? "true" : "false");
        buf_append_cstr(&out, ",\"workspaceHints\":[");
        for (size_t k = 0; k < j->ws_hints.len; k++) {
            if (k > 0) buf_push(&out, ',');
            buf_append_json_cstr(&out, j->ws_hints.items[k]);
        }
        buf_append_cstr(&out, "],\"toolPathHints\":[");
        for (size_t k = 0; k < j->tp_hints.len; k++) {
            if (k > 0) buf_push(&out, ',');
            buf_append_json_cstr(&out, j->tp_hints.items[k]);
        }
        buf_append_cstr(&out, "],\"skillReads\":[");
        for (size_t k = 0; k < j->sr_len; k++) {
            TelSkillRead *sr = &j->skill_reads[k];
            if (k > 0) buf_push(&out, ',');
            buf_append_cstr(&out, "{\"path\":");
            buf_append_json_cstr(&out, sr->path);
            buf_append_cstr(&out, ",\"slug\":");
            buf_append_json_cstr(&out, sr->slug);
            if (sr->prefix) {
                buf_append_cstr(&out, ",\"prefix\":");
                buf_append_json_cstr(&out, sr->prefix);
            }
            buf_append_cstr(&out, ",\"step\":");
            if (sr->has_step) buf_append_i64(&out, sr->step);
            else buf_append(&out, "null", 4);
            buf_append_cstr(&out, ",\"tool\":");
            buf_append_json_cstr(&out, sr->tool);
            buf_append_cstr(&out, ",\"ts\":");
            if (sr->has_ts) buf_append_double(&out, sr->ts);
            else buf_append(&out, "null", 4);
            if (sr->has_is_skill_flag) {
                buf_append_cstr(&out, ",\"isSkillFile\":");
                buf_append_cstr(&out, sr->is_skill_flag ? "true" : "false");
            }
            buf_push(&out, '}');
        }
        buf_append_cstr(&out, "],\"promptMentions\":[");
        for (size_t k = 0; k < j->pm_len; k++) {
            if (k > 0) buf_push(&out, ',');
            buf_push(&out, '[');
            buf_append_json_cstr(&out, j->prompt_mentions[k].token);
            buf_push(&out, ',');
            if (j->prompt_mentions[k].has_ts) buf_append_double(&out, j->prompt_mentions[k].ts);
            else buf_append(&out, "null", 4);
            buf_push(&out, ']');
        }
        buf_append_cstr(&out, "],\"mcpCallCounts\":{");
        for (size_t k = 0; k < j->mcp_counts.len; k++) {
            if (k > 0) buf_push(&out, ',');
            buf_append_json_cstr(&out, j->mcp_counts.items[k].key);
            buf_push(&out, ':');
            buf_append_i64(&out, j->mcp_counts.items[k].count);
        }
        if (j->mcp_invocations.len > 1) {
            qsort(j->mcp_invocations.items, j->mcp_invocations.len, sizeof(char *), cstr_cmp_ptr);
        }
        buf_append_cstr(&out, "},\"mcpInvocations\":[");
        for (size_t k = 0; k < j->mcp_invocations.len; k++) {
            if (k > 0) buf_push(&out, ',');
            buf_append_json_cstr(&out, j->mcp_invocations.items[k]);
        }
        buf_append_cstr(&out, "],\"toolPrefixes\":{");
        for (size_t k = 0; k < j->tool_prefixes.len; k++) {
            if (k > 0) buf_push(&out, ',');
            buf_append_json_cstr(&out, j->tool_prefixes.items[k].key);
            buf_push(&out, ':');
            buf_append_i64(&out, j->tool_prefixes.items[k].count);
        }
        buf_append_cstr(&out, "},\"repoWrites\":[");
        for (size_t k = 0; k < j->rw_len; k++) {
            if (k > 0) buf_push(&out, ',');
            buf_push(&out, '[');
            buf_append_json_cstr(&out, j->repo_writes[k].path);
            buf_push(&out, ',');
            buf_append_i64(&out, j->repo_writes[k].turn);
            buf_push(&out, ']');
        }
        buf_append_cstr(&out, "],\"writeStats\":{");
        for (size_t k = 0; k < j->ws_len; k++) {
            TelWriteStat *ws = &j->write_stats[k];
            if (k > 0) buf_push(&out, ',');
            buf_append_json_cstr(&out, ws->path);
            buf_append_cstr(&out, ":{\"addLines\":0,\"delLines\":0,\"editCount\":");
            buf_append_i64(&out, ws->edit_count);
            buf_append_cstr(&out, ",\"lastTurn\":");
            buf_append_i64(&out, ws->last_turn);
            buf_append_cstr(&out, ",\"approx\":");
            buf_append_cstr(&out, ws->approx ? "true" : "false");
            buf_push(&out, '}');
        }
        buf_append_cstr(&out, "},\"approx\":");
        buf_append_cstr(&out, j->approx ? "true" : "false");
        buf_push(&out, '}');
    }
    buf_push(&out, ']');

    for (size_t i = 0; i < n_jobs; i++) tel_job_free(&jobs[i]);
    free(jobs);

    if (out.oom) {
        buf_free(&out);
        return -1;
    }
    *out_json = out.data;
    return 0;

err_parse:
    buf_free(&kbuf); buf_free(&vbuf);
    for (size_t i = 0; i < n_jobs; i++) tel_job_free(&jobs[i]);
    free(jobs);
    return -1;
}

/* =========================================================================
 * Kernel 3: br_extract_messages_batch
 * 8-core pre-filtered JSONL visible-message extractor for session_archive.py / recent_work.py.
 * ========================================================================= */

typedef enum {
    MAPP_UNKNOWN = 0,
    MAPP_CODEX   = 1,
    MAPP_CLAUDE  = 2,
    MAPP_PI      = 3,
    MAPP_AG      = 4,
    MAPP_CODEM   = 5
} MsgAppKind;

typedef struct {
    char *role;
    char *body;
    char *stamp;
} MsgTriple;

typedef struct {
    MsgTriple *items;
    size_t     len;
    size_t     cap;
} MsgVec;

static void msgvec_init(MsgVec *v) { v->items = NULL; v->len = 0; v->cap = 0; }
static void msgvec_free(MsgVec *v) {
    for (size_t i = 0; i < v->len; i++) {
        free(v->items[i].role);
        free(v->items[i].body);
        free(v->items[i].stamp);
    }
    free(v->items);
    v->items = NULL; v->len = 0; v->cap = 0;
}

static void msgvec_push(MsgVec *v, const char *role, const char *body, size_t blen, const char *stamp) {
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : 32;
        MsgTriple *ni = (MsgTriple *)realloc(v->items, nc * sizeof(MsgTriple));
        if (!ni) return;
        v->items = ni; v->cap = nc;
    }
    v->items[v->len].role = br_strdup_safe(role);
    v->items[v->len].body = br_strndup_safe(body, blen);
    v->items[v->len].stamp = br_strdup_safe(stamp);
    v->len++;
}

static void msgvec_move_triple(MsgVec *dst, MsgTriple *src) {
    if (dst->len == dst->cap) {
        size_t nc = dst->cap ? dst->cap * 2 : 32;
        MsgTriple *ni = (MsgTriple *)realloc(dst->items, nc * sizeof(MsgTriple));
        if (!ni) return;
        dst->items = ni; dst->cap = nc;
    }
    dst->items[dst->len++] = *src;
    src->role = NULL; src->body = NULL; src->stamp = NULL;
}

typedef struct {
    char       *id;
    char       *app_str;
    MsgAppKind  app;
    char       *path;
    int         system_flag;
    int64_t     start_offset;
    int         init_pending_final;

    int         fd;
    size_t      file_size;
    size_t      slice_offset_idx;
    size_t      num_slices;

    int         fallback_unsupported;
    int         io_error;
    int         malformed;
    int         pending_final;
    int64_t     end_offset;
    int64_t     st_dev;
    uint64_t    st_ino;
    int64_t     st_mtime_ns;
    int64_t     st_size;
    char        tail64_hex[129];

    MsgVec      messages;
    MsgVec      posts;
    MsgVec      fallback_msgs;
} MsgFileJob;

typedef struct {
    size_t  file_idx;
    size_t  slice_idx;
    size_t  start;
    size_t  end;
    int     is_chunked;
    int     system_flag;
    int     malformed;
    int     pf_state; /* -1=passthrough/unknown, 0=false, 1=true */
    MsgVec  messages;
    MsgVec  posts;
    MsgVec  fallback_msgs;
} MsgSliceItem;

static void msg_slice_free(MsgSliceItem *s) {
    msgvec_free(&s->messages);
    msgvec_free(&s->posts);
    msgvec_free(&s->fallback_msgs);
}

static void msg_job_free(MsgFileJob *j) {
    free(j->id); free(j->app_str); free(j->path);
    if (j->fd >= 0) { close(j->fd); j->fd = -1; }
    msgvec_free(&j->messages);
    msgvec_free(&j->posts);
    msgvec_free(&j->fallback_msgs);
}

/* Matches session_archive.py:message_text(content) */
static const char *js_parse_message_text(const char *p, const char *end, Buf *out, Buf *kbuf, Buf *vbuf) {
    buf_clear(out);
    p = js_skip_ws(p, end);
    if (p >= end) return NULL;
    if (*p == '"') {
        Buf raw; buf_init(&raw);
        p = js_parse_string(p, end, &raw, JS_UTF8_STRICT);
        if (!p) { buf_free(&raw); return NULL; }
        const char *s = raw.data ? raw.data : ""; size_t n = raw.len;
        trim_unicode_ws(&s, &n);
        buf_append(out, s, n);
        buf_free(&raw);
        return p;
    }
    if (*p == '[') {
        p = js_skip_ws(p + 1, end);
        if (p < end && *p == ']') return p + 1;
        Buf joined; buf_init(&joined);
        int part_cnt = 0;
        for (;;) {
            p = js_skip_ws(p, end);
            if (p < end && *p == '{') {
                p = js_skip_ws(p + 1, end);
                int type_ok = 0, has_txt = 0;
                Buf txt_b; buf_init(&txt_b);
                if (p < end && *p != '}') {
                    for (;;) {
                        const char *k = NULL; size_t klen = 0;
                        p = js_parse_key(p, end, &k, &klen, kbuf, JS_UTF8_STRICT);
                        if (!p) { buf_free(&txt_b); buf_free(&joined); return NULL; }
                        p = js_skip_ws(p, end);
                        if (p >= end || *p != ':') { buf_free(&txt_b); buf_free(&joined); return NULL; }
                        p = js_skip_ws(p + 1, end);
                        if (js_key_eq(k, klen, "type") && p < end && *p == '"') {
                            buf_clear(vbuf);
                            p = js_parse_string(p, end, vbuf, JS_UTF8_STRICT);
                            if (!p) { buf_free(&txt_b); buf_free(&joined); return NULL; }
                            if ((vbuf->len == 4 && memcmp(vbuf->data, "text", 4) == 0) ||
                                (vbuf->len == 10 && memcmp(vbuf->data, "input_text", 10) == 0) ||
                                (vbuf->len == 11 && memcmp(vbuf->data, "output_text", 11) == 0)) {
                                type_ok = 1;
                            }
                        } else if (js_key_eq(k, klen, "text") && p < end && *p == '"') {
                            buf_clear(&txt_b);
                            p = js_parse_string(p, end, &txt_b, JS_UTF8_STRICT);
                            if (!p) { buf_free(&txt_b); buf_free(&joined); return NULL; }
                            has_txt = 1;
                        } else {
                            p = js_skip_value(p, end, 3);
                            if (!p) { buf_free(&txt_b); buf_free(&joined); return NULL; }
                        }
                        p = js_skip_ws(p, end);
                        if (p >= end) { buf_free(&txt_b); buf_free(&joined); return NULL; }
                        if (*p == '}') { p++; break; }
                        if (*p != ',') { buf_free(&txt_b); buf_free(&joined); return NULL; }
                        p = js_skip_ws(p + 1, end);
                    }
                } else if (p < end && *p == '}') {
                    p++;
                } else {
                    buf_free(&txt_b); buf_free(&joined); return NULL;
                }
                if (type_ok && has_txt) {
                    if (part_cnt > 0) buf_push(&joined, '\n');
                    buf_append(&joined, txt_b.data ? txt_b.data : "", txt_b.len);
                    part_cnt++;
                }
                buf_free(&txt_b);
            } else {
                p = js_skip_value(p, end, 2);
                if (!p) { buf_free(&joined); return NULL; }
            }
            p = js_skip_ws(p, end);
            if (p >= end) { buf_free(&joined); return NULL; }
            if (*p == ']') {
                const char *s = joined.data ? joined.data : ""; size_t n = joined.len;
                trim_unicode_ws(&s, &n);
                buf_append(out, s, n);
                buf_free(&joined);
                return p + 1;
            }
            if (*p != ',') { buf_free(&joined); return NULL; }
            p++;
        }
    }
    return js_skip_value(p, end, 2);
}

/* Single-pass quote-indexed classifier for Codex visible-message head prefilter (first <=320 bytes).
 * Exact semantic equivalent of session_archive.py:read_messages() Codex head checks. */
static void codex_msg_head_classify(
    const char *head,
    size_t hlen,
    int *out_has_keep,
    int *out_has_comp,
    int *out_is_tok,
    int *out_is_skip
) {
    int hk = 0, hc = 0, it = 0, is = 0;
    const char *p = head;
    const char *end = head + hlen;
    while (p < end) {
        const char *q = (const char *)memchr(p, '"', (size_t)(end - p));
        if (!q) break;
        size_t rem = (size_t)(end - q);
        if (rem >= 11) {
            switch (q[1]) {
                case 't':
                    if (rem >= 16 && memcmp(q, "\"type\":\"message\"", 16) == 0) { hk = 1; goto done; }
                    if (rem >= 17 && memcmp(q, "\"type\": \"message\"", 17) == 0) { hk = 1; goto done; }
                    if (!it) {
                        if (rem >= 13 && memcmp(q, "\"token_count\"", 13) == 0) it = 1;
                        else if (rem >= 20 && memcmp(q, "\"token_usage_record\"", 20) == 0) it = 1;
                    }
                    if (!is && rem >= 15 && memcmp(q, "\"task_complete\"", 15) == 0) is = 1;
                    break;
                case 'u':
                    if (rem >= 14 && memcmp(q, "\"user_message\"", 14) == 0) { hk = 1; goto done; }
                    break;
                case 'a':
                    if (rem >= 15 && memcmp(q, "\"agent_message\"", 15) == 0) { hk = 1; goto done; }
                    if (!is) {
                        if (rem >= 17 && memcmp(q, "\"agent_reasoning\"", 17) == 0) is = 1;
                        else if (rem >= 18 && memcmp(q, "\"additional_tools\"", 18) == 0) is = 1;
                    }
                    break;
                case 's':
                    if (rem >= 14 && memcmp(q, "\"session_meta\"", 14) == 0) { hk = 1; goto done; }
                    break;
                case 'c':
                    if (!hc && rem >= 11 && memcmp(q, "\"compacted\"", 11) == 0) hc = 1;
                    else if (!is) {
                        if (rem >= 18 && memcmp(q, "\"custom_tool_call\"", 18) == 0) is = 1;
                        else if (rem >= 25 && memcmp(q, "\"custom_tool_call_output\"", 25) == 0) is = 1;
                    }
                    break;
                case 'f':
                    if (!is) {
                        if (rem >= 15 && memcmp(q, "\"function_call\"", 15) == 0) is = 1;
                        else if (rem >= 22 && memcmp(q, "\"function_call_output\"", 22) == 0) is = 1;
                    }
                    break;
                case 'i':
                    if (!is && rem >= 16 && memcmp(q, "\"item_completed\"", 16) == 0) is = 1;
                    break;
                case 'r':
                    if (!is && rem >= 11 && memcmp(q, "\"reasoning\"", 11) == 0) is = 1;
                    break;
                case 'w':
                    if (!is && rem >= 13 && memcmp(q, "\"world_state\"", 13) == 0) is = 1;
                    break;
                default:
                    break;
            }
        }
        p = q + 1;
    }
done:
    *out_has_keep = hk;
    *out_has_comp = hc;
    *out_is_tok = it;
    *out_is_skip = is;
}

/* Check if a giant (>256 KB) line starting with '{' is guaranteed to be skipped
 * by session_archive.py's exact head prefilter provided it ends with '}'. */
static int msg_can_stream_skip_giant(MsgAppKind app, int pf_state, const char *head, size_t avail, int *out_resets_pf) {
    *out_resets_pf = 0;
    if (avail < 320 || head[0] != '{') return 0;
    if (app == MAPP_CODEX) {
        int hk = 0, hc = 0, it = 0, is = 0;
        codex_msg_head_classify(head, 320, &hk, &hc, &it, &is);
        if (!hk && !hc) {
            if (it) return 1;
            if (is) { *out_resets_pf = 1; return 1; }
        } else if (pf_state == 0 && hc && !hk) {
            return 1;
        }
        return 0;
    }
    if (app == MAPP_AG) {
        if (memmem(head, 320, "\"USER_INPUT\"", 12) == NULL &&
            memmem(head, 320, "\"PLANNER_RESPONSE\"", 18) == NULL &&
            (memmem(head, 320, "\"type\":\"", 8) != NULL || memmem(head, 320, "\"type\": \"", 9) != NULL)) {
            return 1;
        }
        return 0;
    }
    if (app == MAPP_CLAUDE || app == MAPP_PI) {
        if (memmem(head, 320, "\"user\"", 6) == NULL &&
            memmem(head, 320, "\"assistant\"", 11) == NULL &&
            memmem(head, 320, "\"message\"", 9) == NULL &&
            (memmem(head, 320, "\"type\":\"", 8) != NULL || memmem(head, 320, "\"type\": \"", 9) != NULL)) {
            return 1;
        }
        return 0;
    }
    return 0;
}

/* Streaming line reader for br_extract_messages_batch:
 * Returns 1 with a normal line in (*out_line, *out_len), 2 if a giant (>256 KB)
 * skippable line was discarded in-place in fixed 512 KB L2-hot memory, or 0 at slice end. */
static int slr_next_line_msg(
    SliceLineReader *r,
    MsgAppKind app,
    int *pf_state,
    const char **out_line,
    size_t *out_len
) {
    if (r->eof || r->cur_off >= r->nom_end) return 0;
    if (r->scan_pos < r->pos) r->scan_pos = r->pos;
    for (;;) {
        if (r->scan_pos < r->filled) {
            const char *nl = (const char *)memchr(r->buf + r->scan_pos, '\n', r->filled - r->scan_pos);
            if (nl) {
                size_t len = (size_t)(nl - (r->buf + r->pos)) + 1;
                *out_line = r->buf + r->pos;
                *out_len = len;
                r->pos += len;
                r->scan_pos = r->pos;
                r->cur_off += len;
                return 1;
            }
            r->scan_pos = r->filled;
        }

        /* Giant-line in-place streaming skip: avoid growing heap buffer to 8-16 MB on skipped tool outputs! */
        int resets_pf = 0;
        if (r->pos == 0 && r->filled >= (256 * 1024) &&
            msg_can_stream_skip_giant(app, *pf_state, r->buf, r->filled, &resets_pf)) {
            size_t line_start_off = r->cur_off;
            char prev2 = r->buf[r->filled - 2];
            char prev1 = r->buf[r->filled - 1];
            size_t io_cap = r->cap < (512 * 1024) ? r->cap : (512 * 1024);
            int rewound = 0;

            r->pos = 0; r->filled = 0; r->scan_pos = 0;
            for (;;) {
                if (r->read_off >= r->file_size) {
                    if (prev1 == '}') {
                        r->cur_off = r->read_off;
                        r->eof = 1;
                        if (resets_pf) *pf_state = 0;
                        return 2;
                    }
                    rewound = 1;
                    break;
                }
                size_t want = io_cap;
                if (want > r->file_size - r->read_off) want = r->file_size - r->read_off;
                ssize_t n;
                do {
                    n = pread(r->fd, r->buf, want, (off_t)r->read_off);
                } while (n < 0 && errno == EINTR);
                if (n <= 0) {
                    if (n == 0 && prev1 == '}') {
                        r->cur_off = r->read_off;
                        r->eof = 1;
                        if (resets_pf) *pf_state = 0;
                        return 2;
                    }
                    rewound = 1;
                    break;
                }
                size_t chunk_off = r->read_off;
                r->read_off += (size_t)n;
                const char *nl = (const char *)memchr(r->buf, '\n', (size_t)n);
                if (nl) {
                    size_t idx = (size_t)(nl - r->buf);
                    char b1 = (idx >= 1) ? r->buf[idx - 1] : prev1;
                    char b2 = (idx >= 2) ? r->buf[idx - 2] : (idx == 1 ? prev1 : prev2);
                    if (b1 == '}' || (b1 == '\r' && b2 == '}')) {
                        r->pos = idx + 1;
                        r->scan_pos = r->pos;
                        r->filled = (size_t)n;
                        r->cur_off = chunk_off + idx + 1;
                        if (resets_pf) *pf_state = 0;
                        return 2;
                    }
                    rewound = 1;
                    break;
                }
                if (n >= 2) {
                    prev2 = r->buf[n - 2];
                    prev1 = r->buf[n - 1];
                } else {
                    prev2 = prev1;
                    prev1 = r->buf[0];
                }
            }
            if (rewound) {
                /* Rare malformed / trailing-whitespace giant line: rewind and read normally for exact parity. */
                r->pos = 0; r->filled = 0; r->scan_pos = 0;
                r->cur_off = line_start_off;
                r->read_off = line_start_off;
                size_t unused_st = 0;
                return slr_next_line(r, out_line, out_len, &unused_st);
            }
        }

        if (!slr_fill(r)) {
            if (r->pos < r->filled) {
                size_t len = r->filled - r->pos;
                *out_line = r->buf + r->pos;
                *out_len = len;
                r->pos = r->filled;
                r->scan_pos = r->pos;
                r->cur_off += len;
                r->eof = 1;
                return 1;
            }
            r->eof = 1;
            return 0;
        }
    }
}

static void scan_msg_slice_fd(SlrArena *arena, const MsgFileJob *job, MsgSliceItem *wi) {
    size_t chunk_cap = wi->is_chunked ? (512 * 1024) : (job->file_size < 512 * 1024 ? (job->file_size + 4096) : (512 * 1024));
    SliceLineReader slr;
    if (!slr_init(&slr, arena, job->fd, job->file_size, wi->start, wi->end, wi->slice_idx == 0, chunk_cap)) return;

    int pf_state = (wi->slice_idx == 0) ? (job->init_pending_final ? 1 : 0) : -1;

    Buf kbuf, vbuf, kind_b, ts_b, ca_b, at_b, role_b, body_b, text_b;
    Buf pl_type, pl_role, pl_phase, pl_src, pl_msg_txt, pl_content, msg_role, msg_content;
    buf_init(&kbuf); buf_init(&vbuf); buf_init(&kind_b); buf_init(&ts_b); buf_init(&ca_b); buf_init(&at_b);
    buf_init(&role_b); buf_init(&body_b); buf_init(&text_b);
    buf_init(&pl_type); buf_init(&pl_role); buf_init(&pl_phase); buf_init(&pl_src);
    buf_init(&pl_msg_txt); buf_init(&pl_content); buf_init(&msg_role); buf_init(&msg_content);

    const char *line = NULL;
    size_t llen = 0;
    int lrc;
    while ((lrc = slr_next_line_msg(&slr, job->app, &pf_state, &line, &llen)) != 0) {
        if (lrc == 2) continue;
        /* Exact session_archive.py:706-747 is_json_obj_line + head pre-filter */
        int is_json_obj_line = 0;
        const char *head = NULL;
        size_t hlen = 0;
        if (llen >= 2 && line[0] == '{' &&
            (line[llen - 1] == '}' ||
             (line[llen - 1] == '\n' && (line[llen - 2] == '}' || (llen >= 3 && line[llen - 2] == '\r' && line[llen - 3] == '}'))))) {
            is_json_obj_line = 1;
            head = line;
            hlen = llen < 320 ? llen : 320;
        } else {
            const char *st = line; size_t sn = llen;
            trim_ascii_ws(&st, &sn);
            if (sn == 0) continue;
            is_json_obj_line = (sn >= 2 && st[0] == '{' && st[sn - 1] == '}');
            head = st;
            hlen = sn < 320 ? sn : 320;
        }

        if (is_json_obj_line) {
            if (job->app == MAPP_CODEX) {
                int has_keep = 0, has_comp = 0, is_tok = 0, is_skip = 0;
                codex_msg_head_classify(head, hlen, &has_keep, &has_comp, &is_tok, &is_skip);
                if (!has_keep && !has_comp) {
                    if (is_tok) continue;
                    if (is_skip) {
                        pf_state = 0;
                        continue;
                    }
                } else if (pf_state == 0 && has_comp && !has_keep) {
                    continue;
                }
            } else if (job->app == MAPP_AG) {
                if (memmem(head, hlen, "\"USER_INPUT\"", 12) == NULL &&
                    memmem(head, hlen, "\"PLANNER_RESPONSE\"", 18) == NULL) {
                    if (llen <= 320 || memmem(head, hlen, "\"type\":\"", 8) != NULL ||
                        memmem(head, hlen, "\"type\": \"", 9) != NULL) {
                        continue;
                    }
                }
            } else if (job->app == MAPP_CLAUDE || job->app == MAPP_PI) {
                if (memmem(head, hlen, "\"user\"", 6) == NULL &&
                    memmem(head, hlen, "\"assistant\"", 11) == NULL &&
                    memmem(head, hlen, "\"message\"", 9) == NULL) {
                    if (llen <= 320 || memmem(head, hlen, "\"type\":\"", 8) != NULL ||
                        memmem(head, hlen, "\"type\": \"", 9) != NULL) {
                        continue;
                    }
                }
            }
        }

        /* Strict UTF-8 check matching json.loads(bytes) */
        if (!utf8_is_valid_buf(line, llen)) {
            wi->malformed++;
            continue;
        }

        const char *p = js_skip_ws(line, line + llen);
        const char *end = line + llen;
        if (p >= end) continue;
        if (*p != '{') {
            const char *after = js_skip_value(p, end, 0);
            if (!after || js_skip_ws(after, end) != end) wi->malformed++;
            continue;
        }

        p = js_skip_ws(p + 1, end);
        buf_clear(&kind_b); buf_clear(&ts_b); buf_clear(&ca_b); buf_clear(&at_b);
        buf_clear(&role_b); buf_clear(&body_b); buf_clear(&text_b);
        buf_clear(&pl_type); buf_clear(&pl_role); buf_clear(&pl_phase); buf_clear(&pl_src);
        buf_clear(&pl_msg_txt); buf_clear(&pl_content); buf_clear(&msg_role); buf_clear(&msg_content);
        int has_pl = 0, pl_is_dict = 1, has_msg_dict = 0;
        MsgVec line_posts; msgvec_init(&line_posts);
        int valid = 1;

        if (p < end && *p != '}') {
            for (;;) {
                const char *k = NULL; size_t klen = 0;
                p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_STRICT);
                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end || *p != ':') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);

                if (js_key_eq(k, klen, "type") && p < end && *p == '"') {
                    buf_clear(&kind_b); p = js_parse_string(p, end, &kind_b, JS_UTF8_STRICT);
                } else if (js_key_eq(k, klen, "timestamp")) {
                    if (p < end && *p == '"') { buf_clear(&ts_b); p = js_parse_string(p, end, &ts_b, JS_UTF8_STRICT); }
                    else if (p < end && *p != 'n') {
                        const char *vs = p; p = js_skip_value(p, end, 1);
                        if (p) { buf_clear(&ts_b); buf_append(&ts_b, vs, (size_t)(p - vs)); }
                    } else { p = js_skip_value(p, end, 1); }
                } else if (js_key_eq(k, klen, "created_at")) {
                    if (p < end && *p == '"') { buf_clear(&ca_b); p = js_parse_string(p, end, &ca_b, JS_UTF8_STRICT); }
                    else { p = js_skip_value(p, end, 1); }
                } else if (job->app == MAPP_CODEM && js_key_eq(k, klen, "at")) {
                    if (p < end && *p == '"') { buf_clear(&at_b); p = js_parse_string(p, end, &at_b, JS_UTF8_STRICT); }
                    else { p = js_skip_value(p, end, 1); }
                } else if (job->app == MAPP_CODEM && js_key_eq(k, klen, "text")) {
                    p = js_parse_message_text(p, end, &text_b, &kbuf, &vbuf);
                } else if (js_key_eq(k, klen, "role") && p < end && *p == '"') {
                    buf_clear(&role_b); p = js_parse_string(p, end, &role_b, JS_UTF8_STRICT);
                } else if (js_key_eq(k, klen, "content")) {
                    p = js_parse_message_text(p, end, &body_b, &kbuf, &vbuf);
                } else if (job->app == MAPP_CODEX && js_key_eq(k, klen, "payload")) {
                    has_pl = 1;
                    if (p < end && *p == 'n') {
                        p = js_skip_value(p, end, 1); /* payload: null -> treated as {} in Python `or {}` */
                    } else if (p < end && *p == '{') {
                        p = js_skip_ws(p + 1, end);
                        if (p < end && *p != '}') {
                            for (;;) {
                                const char *pk = NULL; size_t pklen = 0;
                                p = js_parse_key(p, end, &pk, &pklen, &kbuf, JS_UTF8_STRICT);
                                if (!p) break;
                                p = js_skip_ws(p, end);
                                if (p >= end || *p != ':') { p = NULL; break; }
                                p = js_skip_ws(p + 1, end);
                                if (js_key_eq(pk, pklen, "type") && p < end && *p == '"') {
                                    buf_clear(&pl_type); p = js_parse_string(p, end, &pl_type, JS_UTF8_STRICT);
                                } else if (js_key_eq(pk, pklen, "role") && p < end && *p == '"') {
                                    buf_clear(&pl_role); p = js_parse_string(p, end, &pl_role, JS_UTF8_STRICT);
                                } else if (js_key_eq(pk, pklen, "phase") && p < end && *p == '"') {
                                    buf_clear(&pl_phase); p = js_parse_string(p, end, &pl_phase, JS_UTF8_STRICT);
                                } else if (js_key_eq(pk, pklen, "source")) {
                                    if (p < end && *p == '"') { buf_clear(&pl_src); p = js_parse_string(p, end, &pl_src, JS_UTF8_STRICT); }
                                    else {
                                        const char *vs = p; p = js_skip_value(p, end, 2);
                                        if (p) { buf_clear(&pl_src); buf_append(&pl_src, vs, (size_t)(p - vs)); }
                                    }
                                } else if (js_key_eq(pk, pklen, "message")) {
                                    p = js_parse_message_text(p, end, &pl_msg_txt, &kbuf, &vbuf);
                                } else if (js_key_eq(pk, pklen, "content")) {
                                    p = js_parse_message_text(p, end, &pl_content, &kbuf, &vbuf);
                                } else {
                                    p = js_skip_value(p, end, 2);
                                }
                                if (!p) break;
                                p = js_skip_ws(p, end);
                                if (p >= end) { p = NULL; break; }
                                if (*p == '}') { p++; break; }
                                if (*p != ',') { p = NULL; break; }
                                p = js_skip_ws(p + 1, end);
                            }
                        } else if (p < end && *p == '}') {
                            p++;
                        } else {
                            p = NULL;
                        }
                    } else {
                        pl_is_dict = 0;
                        p = js_skip_value(p, end, 1);
                    }
                } else if ((job->app == MAPP_CLAUDE || job->app == MAPP_PI) && js_key_eq(k, klen, "message")) {
                    if (p < end && *p == '{') {
                        has_msg_dict = 1;
                        p = js_skip_ws(p + 1, end);
                        if (p < end && *p != '}') {
                            for (;;) {
                                const char *mk = NULL; size_t mklen = 0;
                                p = js_parse_key(p, end, &mk, &mklen, &kbuf, JS_UTF8_STRICT);
                                if (!p) break;
                                p = js_skip_ws(p, end);
                                if (p >= end || *p != ':') { p = NULL; break; }
                                p = js_skip_ws(p + 1, end);
                                if (js_key_eq(mk, mklen, "role") && p < end && *p == '"') {
                                    buf_clear(&msg_role); p = js_parse_string(p, end, &msg_role, JS_UTF8_STRICT);
                                } else if (js_key_eq(mk, mklen, "content")) {
                                    p = js_parse_message_text(p, end, &msg_content, &kbuf, &vbuf);
                                } else {
                                    p = js_skip_value(p, end, 2);
                                }
                                if (!p) break;
                                p = js_skip_ws(p, end);
                                if (p >= end) { p = NULL; break; }
                                if (*p == '}') { p++; break; }
                                if (*p != ',') { p = NULL; break; }
                                p = js_skip_ws(p + 1, end);
                            }
                        } else if (p < end && *p == '}') {
                            p++;
                        } else {
                            p = NULL;
                        }
                    } else {
                        p = js_skip_value(p, end, 1);
                    }
                } else if (job->app == MAPP_AG && js_key_eq(k, klen, "tool_calls") && p < end && *p == '[') {
                    p = js_skip_ws(p + 1, end);
                    if (p < end && *p == ']') {
                        p++;
                    } else {
                        for (;;) {
                            p = js_skip_ws(p, end);
                            if (p < end && *p == '{') {
                                p = js_skip_ws(p + 1, end);
                                int is_pm = 0, has_pt = 0;
                                Buf pt_b; buf_init(&pt_b);
                                if (p < end && *p != '}') {
                                    for (;;) {
                                        const char *tk = NULL; size_t tklen = 0;
                                        p = js_parse_key(p, end, &tk, &tklen, &kbuf, JS_UTF8_STRICT);
                                        if (!p) { buf_free(&pt_b); break; }
                                        p = js_skip_ws(p, end);
                                        if (p >= end || *p != ':') { buf_free(&pt_b); p = NULL; break; }
                                        p = js_skip_ws(p + 1, end);
                                        if (js_key_eq(tk, tklen, "name") && p < end && *p == '"') {
                                            buf_clear(&vbuf); p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                                            if (p && vbuf.len == 12 && memcmp(vbuf.data, "post_message", 12) == 0) is_pm = 1;
                                        } else if (js_key_eq(tk, tklen, "args") && p < end && *p == '{') {
                                            p = js_skip_ws(p + 1, end);
                                            if (p < end && *p != '}') {
                                                for (;;) {
                                                    const char *ak = NULL; size_t aklen = 0;
                                                    p = js_parse_key(p, end, &ak, &aklen, &kbuf, JS_UTF8_STRICT);
                                                    if (!p) break;
                                                    p = js_skip_ws(p, end);
                                                    if (p >= end || *p != ':') { p = NULL; break; }
                                                    p = js_skip_ws(p + 1, end);
                                                    if (js_key_eq(ak, aklen, "text")) {
                                                        p = js_parse_message_text(p, end, &pt_b, &kbuf, &vbuf);
                                                        if (p && pt_b.len > 0) has_pt = 1;
                                                    } else {
                                                        p = js_skip_value(p, end, 4);
                                                    }
                                                    if (!p) break;
                                                    p = js_skip_ws(p, end);
                                                    if (p >= end) { p = NULL; break; }
                                                    if (*p == '}') { p++; break; }
                                                    if (*p != ',') { p = NULL; break; }
                                                    p = js_skip_ws(p + 1, end);
                                                }
                                            } else if (p < end && *p == '}') {
                                                p++;
                                            } else {
                                                p = NULL;
                                            }
                                        } else {
                                            p = js_skip_value(p, end, 3);
                                        }
                                        if (!p) { buf_free(&pt_b); break; }
                                        p = js_skip_ws(p, end);
                                        if (p >= end) { buf_free(&pt_b); p = NULL; break; }
                                        if (*p == '}') { p++; break; }
                                        if (*p != ',') { buf_free(&pt_b); p = NULL; break; }
                                        p = js_skip_ws(p + 1, end);
                                    }
                                } else if (p < end && *p == '}') {
                                    p++;
                                } else {
                                    buf_free(&pt_b); p = NULL;
                                }
                                if (!p) break;
                                if (is_pm && has_pt) {
                                    /* Unquote if starts & ends with '"' */
                                    const char *ts_p = pt_b.data; size_t tn_p = pt_b.len;
                                    Buf unq; buf_init(&unq);
                                    if (tn_p >= 2 && ts_p[0] == '"' && ts_p[tn_p - 1] == '"') {
                                        const char *ja = js_parse_string(ts_p, ts_p + tn_p, &unq, JS_UTF8_STRICT);
                                        if (ja && js_skip_ws(ja, ts_p + tn_p) == ts_p + tn_p) {
                                            ts_p = unq.data ? unq.data : ""; tn_p = unq.len;
                                        } else {
                                            while (tn_p > 0 && *ts_p == '"') { ts_p++; tn_p--; }
                                            while (tn_p > 0 && ts_p[tn_p - 1] == '"') { tn_p--; }
                                        }
                                    }
                                    if (tn_p > 0) msgvec_push(&line_posts, "assistant", ts_p, tn_p, "");
                                    buf_free(&unq);
                                }
                                buf_free(&pt_b);
                            } else {
                                p = js_skip_value(p, end, 2);
                                if (!p) break;
                            }
                            p = js_skip_ws(p, end);
                            if (p >= end) { p = NULL; break; }
                            if (*p == ']') { p++; break; }
                            if (*p != ',') { p = NULL; break; }
                            p++;
                        }
                    }
                } else {
                    p = js_skip_value(p, end, 1);
                }

                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end) { valid = 0; break; }
                if (*p == '}') { p++; break; }
                if (*p != ',') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);
            }
        } else if (p < end && *p == '}') {
            p++;
        } else {
            valid = 0;
        }
        if (!valid || js_skip_ws(p, end) != end) {
            wi->malformed++;
            msgvec_free(&line_posts);
            continue;
        }

        const char *stamp = (job->app == MAPP_CODEM) ? (at_b.data ? at_b.data : "") :
                            (ts_b.len > 0 ? ts_b.data : (ca_b.data ? ca_b.data : ""));
        const char *kind = kind_b.data ? kind_b.data : "";
        size_t klen = kind_b.len;

        const char *out_role = "";
        const char *out_body = "";
        size_t out_blen = 0;
        int to_fallback = 0;

        if (job->app == MAPP_CODEX) {
            (void)has_pl;
            if (!pl_is_dict) { msgvec_free(&line_posts); continue; }
            if (klen == 9 && memcmp(kind, "compacted", 9) == 0) {
                char fb_idx_buf[32];
                snprintf(fb_idx_buf, sizeof(fb_idx_buf), "%zu", wi->fallback_msgs.len);
                if (pf_state == 1) {
                    msgvec_push(&wi->messages, "__compacted__", pl_msg_txt.data ? pl_msg_txt.data : "", pl_msg_txt.len, fb_idx_buf);
                } else if (pf_state == -1) {
                    msgvec_push(&wi->messages, "__compacted_if_pending__", pl_msg_txt.data ? pl_msg_txt.data : "", pl_msg_txt.len, fb_idx_buf);
                }
            }
            if (!(klen == 18 && memcmp(kind, "token_usage_record", 18) == 0) &&
                !(pl_type.len == 11 && memcmp(pl_type.data, "token_count", 11) == 0)) {
                pf_state = 0;
            }
            if (klen == 7 && memcmp(kind, "message", 7) == 0) {
                out_role = role_b.data ? role_b.data : "";
                out_body = body_b.data ? body_b.data : "";
                out_blen = body_b.len;
            } else if (klen == 12 && memcmp(kind, "session_meta", 12) == 0) {
                if (pl_src.len > 0 && memmem(pl_src.data, pl_src.len, "subagent", 8) != NULL) {
                    wi->system_flag = 1;
                }
            } else if (klen == 13 && memcmp(kind, "response_item", 13) == 0 &&
                       pl_type.len == 7 && memcmp(pl_type.data, "message", 7) == 0) {
                out_role = pl_role.data ? pl_role.data : "";
                out_body = pl_content.data ? pl_content.data : "";
                out_blen = pl_content.len;
                pf_state = (strcmp(out_role, "assistant") == 0 && out_blen > 0 &&
                            pl_phase.len == 12 && memcmp(pl_phase.data, "final_answer", 12) == 0) ? 1 : 0;
            } else if (klen == 9 && memcmp(kind, "event_msg", 9) == 0) {
                if (pl_type.len == 12 && memcmp(pl_type.data, "user_message", 12) == 0) {
                    out_role = "user";
                    out_body = pl_msg_txt.data ? pl_msg_txt.data : "";
                    out_blen = pl_msg_txt.len;
                    to_fallback = 1;
                } else if (pl_type.len == 13 && memcmp(pl_type.data, "agent_message", 13) == 0) {
                    out_role = "assistant";
                    out_body = pl_msg_txt.data ? pl_msg_txt.data : "";
                    out_blen = pl_msg_txt.len;
                    to_fallback = 1;
                }
            }
        } else if (job->app == MAPP_CODEM) {
            if (klen == 12 && memcmp(kind, "user_message", 12) == 0) {
                out_role = "user";
                out_body = body_b.data ? body_b.data : "";
                out_blen = body_b.len;
            } else if (klen == 14 && memcmp(kind, "assistant_text", 14) == 0) {
                out_role = "assistant";
                out_body = text_b.data ? text_b.data : "";
                out_blen = text_b.len;
            }
        } else if (job->app == MAPP_CLAUDE || job->app == MAPP_PI) {
            if ((klen == 4 && memcmp(kind, "user", 4) == 0) ||
                (klen == 9 && memcmp(kind, "assistant", 9) == 0) ||
                (klen == 7 && memcmp(kind, "message", 7) == 0)) {
                if (has_msg_dict) {
                    out_role = msg_role.len > 0 ? msg_role.data : kind;
                    out_body = msg_content.data ? msg_content.data : "";
                    out_blen = msg_content.len;
                }
            }
        } else if (job->app == MAPP_AG) {
            if (klen == 10 && memcmp(kind, "USER_INPUT", 10) == 0) {
                out_role = "user";
                const char *bs = body_b.data ? body_b.data : "";
                size_t bn = body_b.len;
                const char *u1 = (const char *)memmem(bs, bn, "<USER_REQUEST>", 14);
                if (u1) {
                    const char *inner = u1 + 14;
                    size_t rem = (size_t)((bs + bn) - inner);
                    const char *u2 = (const char *)memmem(inner, rem, "</USER_REQUEST>", 15);
                    bs = inner;
                    bn = u2 ? (size_t)(u2 - inner) : rem;
                    trim_unicode_ws(&bs, &bn);
                }
                out_body = bs;
                out_blen = bn;
            } else if (klen == 16 && memcmp(kind, "PLANNER_RESPONSE", 16) == 0) {
                out_role = "assistant";
                out_body = body_b.data ? body_b.data : "";
                out_blen = body_b.len;
                for (size_t pi = 0; pi < line_posts.len; pi++) {
                    msgvec_push(&wi->posts, "assistant", line_posts.items[pi].body,
                                strlen(line_posts.items[pi].body), stamp);
                }
            }
        }
        msgvec_free(&line_posts);

        if ((strcmp(out_role, "user") == 0 || strcmp(out_role, "assistant") == 0) && out_blen > 0) {
            msgvec_push(to_fallback ? &wi->fallback_msgs : &wi->messages, out_role, out_body, out_blen, stamp);
        }
    }

    wi->pf_state = pf_state;

    buf_free(&kbuf); buf_free(&vbuf); buf_free(&kind_b); buf_free(&ts_b); buf_free(&ca_b); buf_free(&at_b);
    buf_free(&role_b); buf_free(&body_b); buf_free(&text_b);
    buf_free(&pl_type); buf_free(&pl_role); buf_free(&pl_phase); buf_free(&pl_src);
    buf_free(&pl_msg_txt); buf_free(&pl_content); buf_free(&msg_role); buf_free(&msg_content);
    slr_free(&slr);
}

typedef struct {
    MsgFileJob   *jobs;
    MsgSliceItem *items;
    size_t       *order;
} MsgExecCtx;

static void msg_work_fn(size_t idx, void *vctx, SlrArena *arena) {
    MsgExecCtx *ctx = (MsgExecCtx *)vctx;
    MsgSliceItem *wi = &ctx->items[ctx->order ? ctx->order[idx] : idx];
    scan_msg_slice_fd(arena, &ctx->jobs[wi->file_idx], wi);
}

static void serialize_msgvec(Buf *out, const MsgVec *v) {
    buf_push(out, '[');
    for (size_t i = 0; i < v->len; i++) {
        if (i > 0) buf_push(out, ',');
        buf_push(out, '[');
        buf_append_json_cstr(out, v->items[i].role); buf_push(out, ',');
        buf_append_json_cstr(out, v->items[i].body); buf_push(out, ',');
        buf_append_json_cstr(out, v->items[i].stamp);
        buf_push(out, ']');
    }
    buf_push(out, ']');
}

BR_EXPORT int br_extract_messages_batch(const char *sources_json, int max_threads, char **out_json) {
    if (!sources_json || !out_json) return -1;
    *out_json = NULL;

    const char *p = sources_json;
    const char *end = sources_json + strlen(sources_json);
    p = js_skip_ws(p, end);
    if (p >= end || *p != '[') return -1;
    p = js_skip_ws(p + 1, end);

    MsgFileJob *jobs = NULL;
    size_t n_jobs = 0, cap_jobs = 0;
    Buf kbuf, vbuf;
    buf_init(&kbuf); buf_init(&vbuf);

    if (p < end && *p != ']') {
        for (;;) {
            p = js_skip_ws(p, end);
            if (p >= end || *p != '{') goto err_parse;
            p = js_skip_ws(p + 1, end);

            if (n_jobs == cap_jobs) {
                size_t nc = cap_jobs ? cap_jobs * 2 : 32;
                MsgFileJob *nj = (MsgFileJob *)realloc(jobs, nc * sizeof(MsgFileJob));
                if (!nj) goto err_parse;
                jobs = nj; cap_jobs = nc;
            }
            MsgFileJob *j = &jobs[n_jobs++];
            memset(j, 0, sizeof(*j));
            j->fd = -1;
            msgvec_init(&j->messages);
            msgvec_init(&j->posts);
            msgvec_init(&j->fallback_msgs);

            if (p < end && *p != '}') {
                for (;;) {
                    const char *k = NULL; size_t klen = 0;
                    p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_STRICT);
                    if (!p) goto err_parse;
                    p = js_skip_ws(p, end);
                    if (p >= end || *p != ':') goto err_parse;
                    p = js_skip_ws(p + 1, end);

                    if (js_key_eq(k, klen, "id") && p < end && *p == '"') {
                        buf_clear(&vbuf); p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                        if (p) j->id = br_strndup_safe(vbuf.data, vbuf.len);
                    } else if (js_key_eq(k, klen, "app") && p < end && *p == '"') {
                        buf_clear(&vbuf); p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                        if (p) j->app_str = br_strndup_safe(vbuf.data, vbuf.len);
                    } else if (js_key_eq(k, klen, "path") && p < end && *p == '"') {
                        buf_clear(&vbuf); p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                        if (p) j->path = br_strndup_safe(vbuf.data, vbuf.len);
                    } else if (js_key_eq(k, klen, "system")) {
                        p = js_parse_truthy(p, end, &j->system_flag, JS_UTF8_STRICT);
                    } else if (js_key_eq(k, klen, "start_offset")) {
                        p = js_parse_int_like(p, end, &j->start_offset, NULL, JS_UTF8_STRICT);
                    } else if (js_key_eq(k, klen, "pending_final")) {
                        p = js_parse_truthy(p, end, &j->init_pending_final, JS_UTF8_STRICT);
                    } else {
                        p = js_skip_value(p, end, 1);
                    }
                    if (!p) goto err_parse;
                    p = js_skip_ws(p, end);
                    if (p >= end) goto err_parse;
                    if (*p == '}') { p++; break; }
                    if (*p != ',') goto err_parse;
                    p = js_skip_ws(p + 1, end);
                }
            } else if (p < end && *p == '}') {
                p++;
            } else {
                goto err_parse;
            }

            if (j->app_str && j->path) {
                size_t plen = strlen(j->path);
                int is_zst = (plen >= 4 && memcmp(j->path + plen - 4, ".zst", 4) == 0);
                if (is_zst) {
                    j->fallback_unsupported = 1;
                } else if (strcmp(j->app_str, "Codex") == 0) {
                    j->app = MAPP_CODEX;
                } else if (strcmp(j->app_str, "Claude") == 0) {
                    j->app = MAPP_CLAUDE;
                } else if (strcmp(j->app_str, "Pi") == 0) {
                    j->app = MAPP_PI;
                } else if (strcmp(j->app_str, "Antigravity") == 0 || strcmp(j->app_str, "Antigravity CLI") == 0) {
                    j->app = MAPP_AG;
                } else if (strcmp(j->app_str, "CodeM") == 0) {
                    j->app = MAPP_CODEM;
                } else {
                    j->fallback_unsupported = 1;
                }
            } else {
                j->fallback_unsupported = 1;
            }

            p = js_skip_ws(p, end);
            if (p >= end) goto err_parse;
            if (*p == ']') { p++; break; }
            if (*p != ',') goto err_parse;
            p++;
        }
    }
    buf_free(&kbuf); buf_free(&vbuf);

    /* Build slice work queue: split >4 MB files (incl. 1.9 GB Codex rollout) into 8 MB pread slices! */
    MsgSliceItem *items = NULL;
    size_t n_items = 0, cap_items = 0;

    for (size_t i = 0; i < n_jobs; i++) {
        MsgFileJob *j = &jobs[i];
        if (j->fallback_unsupported || !j->path) continue;
        struct stat st;
        int fd = open(j->path, O_RDONLY | O_CLOEXEC);
        if (fd < 0 || fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size < 0) {
            if (fd >= 0) close(fd);
            j->io_error = 1;
            continue;
        }
#ifdef F_RDAHEAD
        (void)fcntl(fd, F_RDAHEAD, 1);
#endif
        j->fd = fd;
        j->file_size = (size_t)st.st_size;
        j->st_dev = (int64_t)st.st_dev;
        j->st_ino = (uint64_t)st.st_ino;
        j->st_mtime_ns = BR_STAT_MTIME_NS(st);
        j->st_size = (int64_t)st.st_size;
        j->end_offset = (int64_t)j->file_size;
        j->pending_final = j->init_pending_final;

        if ((size_t)j->start_offset >= j->file_size) {
            j->end_offset = j->start_offset;
            close(j->fd); j->fd = -1;
            continue;
        }
        size_t rem = j->file_size - (size_t)j->start_offset;
        size_t first_idx = n_items;
        size_t cur = (size_t)j->start_offset;
        if (rem > BR_CHUNK_THRESHOLD) {
            while (cur < j->file_size) {
                size_t next = (cur + BR_CHUNK_SIZE < j->file_size) ? (cur + BR_CHUNK_SIZE) : j->file_size;
                if (n_items == cap_items) {
                    size_t nc = cap_items ? cap_items * 2 : 128;
                    MsgSliceItem *ni = (MsgSliceItem *)realloc(items, nc * sizeof(MsgSliceItem));
                    if (!ni) goto err_exec;
                    items = ni; cap_items = nc;
                }
                MsgSliceItem *wi = &items[n_items++];
                memset(wi, 0, sizeof(*wi));
                wi->file_idx = i;
                wi->slice_idx = n_items - 1 - first_idx;
                wi->start = cur;
                wi->end = next;
                wi->is_chunked = 1;
                wi->pf_state = -1;
                msgvec_init(&wi->messages);
                msgvec_init(&wi->posts);
                msgvec_init(&wi->fallback_msgs);
                cur = next;
            }
        } else {
            if (n_items == cap_items) {
                size_t nc = cap_items ? cap_items * 2 : 128;
                MsgSliceItem *ni = (MsgSliceItem *)realloc(items, nc * sizeof(MsgSliceItem));
                if (!ni) goto err_exec;
                items = ni; cap_items = nc;
            }
            MsgSliceItem *wi = &items[n_items++];
            memset(wi, 0, sizeof(*wi));
            wi->file_idx = i;
            wi->slice_idx = 0;
            wi->start = cur;
            wi->end = j->file_size;
            wi->is_chunked = 0;
            wi->pf_state = -1;
            msgvec_init(&wi->messages);
            msgvec_init(&wi->posts);
            msgvec_init(&wi->fallback_msgs);
        }
        j->slice_offset_idx = first_idx;
        j->num_slices = n_items - first_idx;
    }

    size_t *order = (size_t *)malloc((n_items ? n_items : 1) * sizeof(size_t));
    if (order) {
        size_t op = 0;
        for (size_t k = 0; k < n_items; k++) if (items[k].is_chunked) order[op++] = k;
        for (size_t k = 0; k < n_items; k++) if (!items[k].is_chunked) order[op++] = k;
    }
    MsgExecCtx mctx = {jobs, items, order};
    run_parallel(n_items, max_threads, msg_work_fn, &mctx);
    free(order);

    /* Merge slices in ascending byte-offset order per file, preserving exact pending_final & __compacted__ */
    for (size_t i = 0; i < n_jobs; i++) {
        MsgFileJob *j = &jobs[i];
        if (j->num_slices > 0) {
            int cur_pf = j->init_pending_final ? 1 : 0;
            for (size_t s = 0; s < j->num_slices; s++) {
                MsgSliceItem *wi = &items[j->slice_offset_idx + s];
                j->system_flag |= wi->system_flag;
                j->malformed += wi->malformed;
                size_t fb_base = j->fallback_msgs.len;
                for (size_t mi = 0; mi < wi->messages.len; mi++) {
                    MsgTriple *mt = &wi->messages.items[mi];
                    int is_comp_if = (mt->role && strcmp(mt->role, "__compacted_if_pending__") == 0);
                    int is_comp = (mt->role && strcmp(mt->role, "__compacted__") == 0);
                    if (is_comp_if || is_comp) {
                        if (is_comp_if && !cur_pf) continue;
                        if (is_comp_if) {
                            free(mt->role);
                            mt->role = br_strdup_safe("__compacted__");
                        }
                        size_t local_fb = (mt->stamp && mt->stamp[0]) ? (size_t)strtoull(mt->stamp, NULL, 10) : 0;
                        char gbuf[32];
                        snprintf(gbuf, sizeof(gbuf), "%zu", fb_base + local_fb);
                        free(mt->stamp);
                        mt->stamp = br_strdup_safe(gbuf);
                        msgvec_move_triple(&j->messages, mt);
                    } else {
                        msgvec_move_triple(&j->messages, mt);
                    }
                }
                for (size_t pi = 0; pi < wi->posts.len; pi++) {
                    msgvec_move_triple(&j->posts, &wi->posts.items[pi]);
                }
                for (size_t fi = 0; fi < wi->fallback_msgs.len; fi++) {
                    msgvec_move_triple(&j->fallback_msgs, &wi->fallback_msgs.items[fi]);
                }
                if (wi->pf_state != -1) cur_pf = wi->pf_state;
                msg_slice_free(wi);
            }
            j->pending_final = cur_pf;
        }
        if (j->fd >= 0) {
            if (j->malformed == 0 && j->file_size >= 64) {
                unsigned char tail[64];
                ssize_t tr = pread(j->fd, tail, 64, (off_t)(j->file_size - 64));
                if (tr == 64 && tail[63] == '\n') {
                    static const char hex[] = "0123456789abcdef";
                    for (int k = 0; k < 64; k++) {
                        j->tail64_hex[k * 2]     = hex[(tail[k] >> 4) & 0xF];
                        j->tail64_hex[k * 2 + 1] = hex[tail[k] & 0xF];
                    }
                    j->tail64_hex[128] = '\0';
                }
            }
            close(j->fd);
            j->fd = -1;
        }
    }
    free(items);
    items = NULL;

    Buf out;
    buf_init(&out);
    buf_reserve(&out, n_jobs * 1024 + 64);
    buf_push(&out, '[');
    for (size_t i = 0; i < n_jobs; i++) {
        MsgFileJob *j = &jobs[i];
        if (i > 0) buf_push(&out, ',');
        buf_append_cstr(&out, "{\"id\":");
        buf_append_json_cstr(&out, j->id ? j->id : "");
        if (j->fallback_unsupported) {
            buf_append_cstr(&out, ",\"fallback\":true}");
            continue;
        }
        if (j->io_error) {
            buf_append_cstr(&out, ",\"error\":true}");
            continue;
        }
        buf_append_cstr(&out, ",\"messages\":");
        serialize_msgvec(&out, &j->messages);
        buf_append_cstr(&out, ",\"posts\":");
        serialize_msgvec(&out, &j->posts);
        buf_append_cstr(&out, ",\"fallbackMsgs\":");
        serialize_msgvec(&out, &j->fallback_msgs);
        buf_append_cstr(&out, ",\"system\":");
        buf_append_cstr(&out, j->system_flag ? "true" : "false");
        buf_append_cstr(&out, ",\"pendingFinal\":");
        buf_append_cstr(&out, j->pending_final ? "true" : "false");
        buf_append_cstr(&out, ",\"malformed\":");
        buf_append_i64(&out, (int64_t)j->malformed);
        buf_append_cstr(&out, ",\"endOffset\":");
        buf_append_i64(&out, j->end_offset);
        buf_append_cstr(&out, ",\"stat\":[");
        buf_append_i64(&out, j->st_dev); buf_push(&out, ',');
        buf_append_u64(&out, j->st_ino); buf_push(&out, ',');
        buf_append_i64(&out, j->st_mtime_ns); buf_push(&out, ',');
        buf_append_i64(&out, j->st_size);
        buf_append_cstr(&out, "]");
        if (j->tail64_hex[0]) {
            buf_append_cstr(&out, ",\"tail64Hex\":");
            buf_append_json_cstr(&out, j->tail64_hex);
        }
        buf_push(&out, '}');
    }
    buf_push(&out, ']');

    for (size_t i = 0; i < n_jobs; i++) msg_job_free(&jobs[i]);
    free(jobs);

    if (out.oom) {
        buf_free(&out);
        return -1;
    }
    *out_json = out.data;
    return 0;

err_exec:
    for (size_t i = 0; i < n_items; i++) msg_slice_free(&items[i]);
    free(items);
err_parse:
    buf_free(&kbuf); buf_free(&vbuf);
    for (size_t i = 0; i < n_jobs; i++) msg_job_free(&jobs[i]);
    free(jobs);
    return -1;
}

/* =========================================================================
 * Kernel 5: br_scan_external_heads_batch
 * 8-core lock-free Claude & Pi JSONL head/summary extractor for external_sessions.py.
 * Mirrors _inspect_claude_jsonl_head & _inspect_pi_jsonl_head with strict RFC 8259
 * validation on every line (never skips malformed lines; Python owns noise & scrub).
 * ========================================================================= */

typedef enum {
    EXT_AGENT_UNKNOWN = 0,
    EXT_AGENT_CLAUDE  = 1,
    EXT_AGENT_PI      = 2
} ExtHeadAgent;

typedef struct {
    StrVec *groups;
    size_t  len;
    size_t  cap;
} StrVecList;

static void svlist_init(StrVecList *l) { l->groups = NULL; l->len = 0; l->cap = 0; }
static void svlist_free(StrVecList *l) {
    for (size_t i = 0; i < l->len; i++) strvec_free(&l->groups[i]);
    free(l->groups);
    l->groups = NULL; l->len = 0; l->cap = 0;
}

static int svlist_push_move(StrVecList *l, StrVec *src) {
    if (l->len == l->cap) {
        size_t nc = l->cap ? l->cap * 2 : 16;
        StrVec *ng = (StrVec *)realloc(l->groups, nc * sizeof(StrVec));
        if (!ng) return 0;
        l->groups = ng;
        l->cap = nc;
    }
    l->groups[l->len++] = *src;
    src->items = NULL; src->len = 0; src->cap = 0;
    return 1;
}

typedef struct {
    char        *id;
    ExtHeadAgent agent;
    char        *path;
    size_t       file_size;

    int          fallback;
    int          io_error;
    int64_t      st_dev;
    uint64_t     st_ino;
    int64_t      st_mtime_ns;
    int64_t      st_size;
    int64_t      st_mode;
    int64_t      malformed_lines;
    char        *cwd;
    char        *title;
    char        *sid;
    char        *model;
    double       max_ts;
    StrVecList   user_texts;
} ExtHeadJob;

static void ext_head_job_free(ExtHeadJob *j) {
    free(j->id);
    free(j->path);
    free(j->cwd);
    free(j->title);
    free(j->sid);
    free(j->model);
    svlist_free(&j->user_texts);
}

/* Parse optional string value (str -> out, null/false -> empty, other JSON -> sets *out_non_str=1). */
static const char *js_parse_opt_str_strict(
    const char *p, const char *end, Buf *out, int *out_non_str, int *out_is_str
) {
    buf_clear(out);
    if (out_is_str) *out_is_str = 0;
    p = js_skip_ws(p, end);
    if (p >= end) return NULL;
    if (*p == '"') {
        if (out_is_str) *out_is_str = 1;
        return js_parse_string(p, end, out, JS_UTF8_STRICT);
    }
    if ((end - p >= 4 && memcmp(p, "null", 4) == 0) ||
        (end - p >= 5 && memcmp(p, "false", 5) == 0)) {
        return js_skip_value(p, end, 2);
    }
    if (out_non_str) *out_non_str = 1;
    return js_skip_value(p, end, 2);
}

/* Parse Claude/Pi message content:
 * - string -> trimmed string pushed into out_parts
 * - list -> for each dict: if type=="tool_result" sets *out_has_tool_result=1;
 *           if type=="text" pushes trimmed text into out_parts. */
static const char *js_parse_ext_content(
    const char *p, const char *end,
    StrVec *out_parts, int *out_has_tool_result, int *out_fallback,
    Buf *kbuf, Buf *vbuf
) {
    p = js_skip_ws(p, end);
    if (p >= end) return NULL;
    if (*p == '"') {
        buf_clear(vbuf);
        p = js_parse_string(p, end, vbuf, JS_UTF8_STRICT);
        if (!p) return NULL;
        const char *s = vbuf->data ? vbuf->data : "";
        size_t n = vbuf->len;
        trim_unicode_ws(&s, &n);
        if (n > 0) strvec_push(out_parts, s, n);
        return p;
    }
    if (*p == '[') {
        p = js_skip_ws(p + 1, end);
        if (p < end && *p == ']') return p + 1;
        Buf pt_type, pt_text;
        buf_init(&pt_type); buf_init(&pt_text);
        for (;;) {
            p = js_skip_ws(p, end);
            if (p < end && *p == '{') {
                p = js_skip_ws(p + 1, end);
                buf_clear(&pt_type);
                buf_clear(&pt_text);
                int text_non_str = 0;
                if (p < end && *p != '}') {
                    for (;;) {
                        const char *k = NULL; size_t klen = 0;
                        p = js_parse_key(p, end, &k, &klen, kbuf, JS_UTF8_STRICT);
                        if (!p) { buf_free(&pt_type); buf_free(&pt_text); return NULL; }
                        p = js_skip_ws(p, end);
                        if (p >= end || *p != ':') { buf_free(&pt_type); buf_free(&pt_text); return NULL; }
                        p = js_skip_ws(p + 1, end);
                        if (js_key_eq(k, klen, "type")) {
                            int ns = 0;
                            p = js_parse_opt_str_strict(p, end, &pt_type, &ns, NULL);
                            if (ns) buf_clear(&pt_type);
                        } else if (js_key_eq(k, klen, "text")) {
                            p = js_parse_opt_str_strict(p, end, &pt_text, &text_non_str, NULL);
                        } else {
                            p = js_skip_value(p, end, 4);
                        }
                        if (!p) { buf_free(&pt_type); buf_free(&pt_text); return NULL; }
                        p = js_skip_ws(p, end);
                        if (p >= end) { buf_free(&pt_type); buf_free(&pt_text); return NULL; }
                        if (*p == '}') { p++; break; }
                        if (*p != ',') { buf_free(&pt_type); buf_free(&pt_text); return NULL; }
                        p = js_skip_ws(p + 1, end);
                    }
                } else if (p < end && *p == '}') {
                    p++;
                } else {
                    buf_free(&pt_type); buf_free(&pt_text); return NULL;
                }
                if (pt_type.len == 11 && memcmp(pt_type.data, "tool_result", 11) == 0) {
                    *out_has_tool_result = 1;
                } else if (pt_type.len == 4 && memcmp(pt_type.data, "text", 4) == 0) {
                    if (text_non_str) {
                        *out_fallback = 1;
                    } else if (pt_text.len > 0) {
                        const char *s = pt_text.data;
                        size_t n = pt_text.len;
                        trim_unicode_ws(&s, &n);
                        if (n > 0) strvec_push(out_parts, s, n);
                    }
                }
            } else {
                p = js_skip_value(p, end, 3);
                if (!p) { buf_free(&pt_type); buf_free(&pt_text); return NULL; }
            }
            p = js_skip_ws(p, end);
            if (p >= end) { buf_free(&pt_type); buf_free(&pt_text); return NULL; }
            if (*p == ']') { buf_free(&pt_type); buf_free(&pt_text); return p + 1; }
            if (*p != ',') { buf_free(&pt_type); buf_free(&pt_text); return NULL; }
            p++;
        }
    }
    return js_skip_value(p, end, 3);
}

static void scan_one_ext_head(ExtHeadJob *job, SlrArena *arena) {
    if (job->fallback || !job->path) return;
    int fd = open(job->path, O_RDONLY | O_CLOEXEC);
    struct stat st;
    if (fd < 0 || fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size < 0) {
        if (fd >= 0) close(fd);
        job->io_error = 1;
        return;
    }
    job->st_dev = (int64_t)st.st_dev;
    job->st_ino = (uint64_t)st.st_ino;
    job->st_mtime_ns = BR_STAT_MTIME_NS(st);
    job->st_size = (int64_t)st.st_size;
    job->st_mode = (int64_t)st.st_mode;
#ifdef F_RDAHEAD
    (void)fcntl(fd, F_RDAHEAD, 1);
#endif
    size_t fsize = (size_t)st.st_size;
    if (fsize == 0) { close(fd); return; }

    size_t chunk_cap = fsize < (512 * 1024) ? (fsize + 4096) : (512 * 1024);
    SliceLineReader slr;
    if (!slr_init(&slr, arena, fd, fsize, 0, fsize, 1, chunk_cap)) {
        close(fd);
        job->io_error = 1;
        return;
    }

    Buf kbuf, vbuf, ev_type, ts_b, cwd_b, ct_b, at_b, sum_b, id_b, mid_b, msg_role;
    buf_init(&kbuf); buf_init(&vbuf); buf_init(&ev_type); buf_init(&ts_b);
    buf_init(&cwd_b); buf_init(&ct_b); buf_init(&at_b); buf_init(&sum_b);
    buf_init(&id_b); buf_init(&mid_b); buf_init(&msg_role);

    const char *line = NULL;
    size_t llen = 0, lstart_unused = 0;
    while (slr_next_line(&slr, &line, &llen, &lstart_unused)) {
        /* Exact external_sessions.py empty-line skip */
        if (llen == 0 || line[0] == '\n' || line[0] == '\r') continue;
        if (line[0] == ' ' || line[0] == '\t') {
            const char *st_l = line; size_t sn = llen;
            trim_ascii_ws(&st_l, &sn);
            if (sn == 0) continue;
        }

        const char *end = line + llen;
        const char *p = js_skip_ws(line, end);
        if (p >= end || *p != '{') {
            job->malformed_lines++;
            continue;
        }
        p = js_skip_ws(p + 1, end);

        buf_clear(&ev_type); buf_clear(&ts_b); buf_clear(&cwd_b);
        buf_clear(&ct_b); buf_clear(&at_b); buf_clear(&sum_b);
        buf_clear(&id_b); buf_clear(&mid_b); buf_clear(&msg_role);
        int has_type = 0, type_non_str = 0;
        int cwd_is_str = 0, cwd_non_str = 0;
        int ct_non_str = 0, at_non_str = 0, sum_non_str = 0;
        int id_non_str = 0, mid_non_str = 0, role_non_str = 0;
        int msg_is_dict = 0, has_tool_result = 0, line_fallback = 0;
        StrVec line_parts;
        strvec_init(&line_parts);
        int valid = 1;

        if (p < end && *p != '}') {
            for (;;) {
                const char *k = NULL; size_t klen = 0;
                p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_STRICT);
                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end || *p != ':') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);

                if (js_key_eq(k, klen, "type")) {
                    has_type = 1;
                    p = js_parse_opt_str_strict(p, end, &ev_type, &type_non_str, NULL);
                } else if (js_key_eq(k, klen, "timestamp")) {
                    buf_clear(&ts_b);
                    if (p < end && *p == '"') {
                        p = js_parse_string(p, end, &ts_b, JS_UTF8_STRICT);
                    } else {
                        p = js_skip_value(p, end, 1);
                    }
                } else if (js_key_eq(k, klen, "cwd")) {
                    p = js_parse_opt_str_strict(p, end, &cwd_b, &cwd_non_str, &cwd_is_str);
                } else if (job->agent == EXT_AGENT_CLAUDE && js_key_eq(k, klen, "customTitle")) {
                    p = js_parse_opt_str_strict(p, end, &ct_b, &ct_non_str, NULL);
                } else if (job->agent == EXT_AGENT_CLAUDE && js_key_eq(k, klen, "aiTitle")) {
                    p = js_parse_opt_str_strict(p, end, &at_b, &at_non_str, NULL);
                } else if (job->agent == EXT_AGENT_CLAUDE && js_key_eq(k, klen, "summary")) {
                    p = js_parse_opt_str_strict(p, end, &sum_b, &sum_non_str, NULL);
                } else if (job->agent == EXT_AGENT_PI && js_key_eq(k, klen, "id")) {
                    p = js_parse_opt_str_strict(p, end, &id_b, &id_non_str, NULL);
                } else if (job->agent == EXT_AGENT_PI && js_key_eq(k, klen, "modelId")) {
                    p = js_parse_opt_str_strict(p, end, &mid_b, &mid_non_str, NULL);
                } else if (js_key_eq(k, klen, "message")) {
                    /* Fast skip message payload if we already know type cannot be a user message! */
                    int skip_msg = 0;
                    if (has_type && !type_non_str) {
                        if (job->agent == EXT_AGENT_CLAUDE && !(ev_type.len == 4 && memcmp(ev_type.data, "user", 4) == 0)) {
                            skip_msg = 1;
                        } else if (job->agent == EXT_AGENT_PI && !(ev_type.len == 7 && memcmp(ev_type.data, "message", 7) == 0)) {
                            skip_msg = 1;
                        }
                    }
                    if (skip_msg) {
                        p = js_skip_value(p, end, 1);
                    } else if (p < end && *p == '{') {
                        msg_is_dict = 1;
                        strvec_free(&line_parts);
                        has_tool_result = 0;
                        buf_clear(&msg_role);
                        role_non_str = 0;
                        int has_role = 0;
                        p = js_skip_ws(p + 1, end);
                        if (p < end && *p != '}') {
                            for (;;) {
                                const char *mk = NULL; size_t mklen = 0;
                                p = js_parse_key(p, end, &mk, &mklen, &kbuf, JS_UTF8_STRICT);
                                if (!p) { valid = 0; break; }
                                p = js_skip_ws(p, end);
                                if (p >= end || *p != ':') { valid = 0; break; }
                                p = js_skip_ws(p + 1, end);
                                if (js_key_eq(mk, mklen, "role")) {
                                    has_role = 1;
                                    p = js_parse_opt_str_strict(p, end, &msg_role, &role_non_str, NULL);
                                } else if (js_key_eq(mk, mklen, "content")) {
                                    if (job->agent == EXT_AGENT_PI && has_role && !role_non_str &&
                                        !(msg_role.len == 4 && memcmp(msg_role.data, "user", 4) == 0)) {
                                        p = js_skip_value(p, end, 2);
                                    } else {
                                        strvec_free(&line_parts);
                                        has_tool_result = 0;
                                        p = js_parse_ext_content(p, end, &line_parts, &has_tool_result, &line_fallback, &kbuf, &vbuf);
                                    }
                                } else {
                                    p = js_skip_value(p, end, 2);
                                }
                                if (!p) { valid = 0; break; }
                                p = js_skip_ws(p, end);
                                if (p >= end) { valid = 0; break; }
                                if (*p == '}') { p++; break; }
                                if (*p != ',') { valid = 0; break; }
                                p = js_skip_ws(p + 1, end);
                            }
                        } else if (p < end && *p == '}') {
                            p++;
                        } else {
                            valid = 0;
                        }
                    } else if (job->agent == EXT_AGENT_CLAUDE) {
                        msg_is_dict = 0;
                        strvec_free(&line_parts);
                        has_tool_result = 0;
                        p = js_parse_ext_content(p, end, &line_parts, &has_tool_result, &line_fallback, &kbuf, &vbuf);
                    } else {
                        msg_is_dict = 0;
                        p = js_skip_value(p, end, 1);
                    }
                } else {
                    p = js_skip_value(p, end, 1);
                }

                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, end);
                if (p >= end) { valid = 0; break; }
                if (*p == '}') { p++; break; }
                if (*p != ',') { valid = 0; break; }
                p = js_skip_ws(p + 1, end);
            }
        } else if (p < end && *p == '}') {
            p++;
        } else {
            valid = 0;
        }

        if (!valid || js_skip_ws(p, end) != end) {
            job->malformed_lines++;
            strvec_free(&line_parts);
            continue;
        }

        if (type_non_str) {
            job->fallback = 1;
            strvec_free(&line_parts);
            break;
        }

        /* Line is 100% valid JSON object: commit state identically to external_sessions.py */
        if (ts_b.len > 0) {
            double ts_sec = 0.0;
            if (parse_iso_timestamp_str(ts_b.data, ts_b.len, &ts_sec) && ts_sec > job->max_ts) {
                job->max_ts = ts_sec;
            }
        }

        if (job->agent == EXT_AGENT_CLAUDE) {
            if ((!job->cwd || !job->cwd[0]) && cwd_is_str && cwd_b.len > 0) {
                const char *cs = cwd_b.data; size_t cn = cwd_b.len;
                trim_unicode_ws(&cs, &cn);
                if (cn > 0) {
                    char *nc = br_strndup_safe(cs, cn);
                    free(job->cwd);
                    job->cwd = nc;
                }
            }
            if ((ev_type.len == 12 && memcmp(ev_type.data, "custom-title", 12) == 0) ||
                (ev_type.len == 8 && memcmp(ev_type.data, "ai-title", 8) == 0)) {
                if (ct_non_str || at_non_str) { job->fallback = 1; strvec_free(&line_parts); break; }
                const char *ts_s = (ct_b.len > 0) ? ct_b.data : (at_b.len > 0 ? at_b.data : "");
                size_t ts_n = (ct_b.len > 0) ? ct_b.len : at_b.len;
                trim_unicode_ws(&ts_s, &ts_n);
                if (ts_n > 0) {
                    char *nt = br_strndup_safe(ts_s, ts_n);
                    free(job->title);
                    job->title = nt;
                }
            } else if (ev_type.len == 7 && memcmp(ev_type.data, "summary", 7) == 0 && (!job->title || !job->title[0])) {
                if (sum_non_str) { job->fallback = 1; strvec_free(&line_parts); break; }
                const char *ss = sum_b.data ? sum_b.data : "";
                size_t sn = sum_b.len;
                trim_unicode_ws(&ss, &sn);
                if (sn > 0) {
                    char *nt = br_strndup_safe(ss, sn);
                    free(job->title);
                    job->title = nt;
                }
            } else if (ev_type.len == 4 && memcmp(ev_type.data, "user", 4) == 0) {
                if (!has_tool_result) {
                    if (line_fallback) { job->fallback = 1; strvec_free(&line_parts); break; }
                    if (line_parts.len > 0) {
                        svlist_push_move(&job->user_texts, &line_parts);
                    }
                }
            }
        } else if (job->agent == EXT_AGENT_PI) {
            if (ev_type.len == 7 && memcmp(ev_type.data, "session", 7) == 0) {
                if (id_non_str || cwd_non_str) { job->fallback = 1; strvec_free(&line_parts); break; }
                if (id_b.len > 0) {
                    const char *is = id_b.data; size_t in_l = id_b.len;
                    trim_unicode_ws(&is, &in_l);
                    if (in_l > 0) {
                        char *ni = br_strndup_safe(is, in_l);
                        free(job->sid);
                        job->sid = ni;
                    }
                }
                if (cwd_b.len > 0) {
                    const char *cs = cwd_b.data; size_t cn = cwd_b.len;
                    trim_unicode_ws(&cs, &cn);
                    if (cn > 0) {
                        char *nc = br_strndup_safe(cs, cn);
                        free(job->cwd);
                        job->cwd = nc;
                    }
                }
            } else if (ev_type.len == 12 && memcmp(ev_type.data, "model_change", 12) == 0) {
                if (mid_non_str) { job->fallback = 1; strvec_free(&line_parts); break; }
                if (mid_b.len > 0) {
                    const char *ms = mid_b.data; size_t mn = mid_b.len;
                    trim_unicode_ws(&ms, &mn);
                    if (mn > 0) {
                        char *nm = br_strndup_safe(ms, mn);
                        free(job->model);
                        job->model = nm;
                    }
                }
            } else if (ev_type.len == 7 && memcmp(ev_type.data, "message", 7) == 0) {
                if (msg_is_dict) {
                    if (role_non_str) { job->fallback = 1; strvec_free(&line_parts); break; }
                    if (msg_role.len == 4 && memcmp(msg_role.data, "user", 4) == 0) {
                        if (line_fallback) { job->fallback = 1; strvec_free(&line_parts); break; }
                        if (line_parts.len > 0) {
                            svlist_push_move(&job->user_texts, &line_parts);
                        }
                    }
                }
            }
        }
        strvec_free(&line_parts);
    }

    buf_free(&kbuf); buf_free(&vbuf); buf_free(&ev_type); buf_free(&ts_b);
    buf_free(&cwd_b); buf_free(&ct_b); buf_free(&at_b); buf_free(&sum_b);
    buf_free(&id_b); buf_free(&mid_b); buf_free(&msg_role);
    slr_free(&slr);
    close(fd);
}

typedef struct {
    ExtHeadJob *jobs;
    size_t     *order;
} ExtHeadCtx;

static void ext_head_work_fn(size_t idx, void *vctx, SlrArena *arena) {
    ExtHeadCtx *ctx = (ExtHeadCtx *)vctx;
    size_t ji = ctx->order ? ctx->order[idx] : idx;
    scan_one_ext_head(&ctx->jobs[ji], arena);
}

static const ExtHeadJob *g_ext_sort_jobs = NULL;
static int cmp_ext_size_desc(const void *a, const void *b) {
    size_t ia = *(const size_t *)a;
    size_t ib = *(const size_t *)b;
    size_t sa = g_ext_sort_jobs[ia].file_size;
    size_t sb = g_ext_sort_jobs[ib].file_size;
    if (sa < sb) return 1;
    if (sa > sb) return -1;
    return (ia > ib) - (ia < ib);
}

static pthread_mutex_t g_ext_sort_mu = PTHREAD_MUTEX_INITIALIZER;

BR_EXPORT int br_scan_external_heads_batch(const char *entries_json, int max_threads, char **out_json) {
    if (!entries_json || !out_json) return -1;
    *out_json = NULL;

    const char *p = entries_json;
    const char *end = entries_json + strlen(entries_json);
    p = js_skip_ws(p, end);
    if (p >= end || *p != '[') return -1;
    p = js_skip_ws(p + 1, end);

    ExtHeadJob *jobs = NULL;
    size_t n_jobs = 0, cap_jobs = 0;
    Buf kbuf, vbuf;
    buf_init(&kbuf); buf_init(&vbuf);

    if (p < end && *p != ']') {
        for (;;) {
            p = js_skip_ws(p, end);
            if (p >= end || *p != '{') goto err_parse;
            p = js_skip_ws(p + 1, end);

            if (n_jobs == cap_jobs) {
                size_t nc = cap_jobs ? cap_jobs * 2 : 64;
                ExtHeadJob *nj = (ExtHeadJob *)realloc(jobs, nc * sizeof(ExtHeadJob));
                if (!nj) goto err_parse;
                jobs = nj; cap_jobs = nc;
            }
            ExtHeadJob *j = &jobs[n_jobs++];
            memset(j, 0, sizeof(*j));
            svlist_init(&j->user_texts);

            if (p < end && *p != '}') {
                for (;;) {
                    const char *k = NULL; size_t klen = 0;
                    p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_STRICT);
                    if (!p) goto err_parse;
                    p = js_skip_ws(p, end);
                    if (p >= end || *p != ':') goto err_parse;
                    p = js_skip_ws(p + 1, end);

                    if (js_key_eq(k, klen, "id") && p < end && *p == '"') {
                        buf_clear(&vbuf);
                        p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                        if (p) { free(j->id); j->id = br_strndup_safe(vbuf.data, vbuf.len); }
                    } else if ((js_key_eq(k, klen, "agent") || js_key_eq(k, klen, "app")) && p < end && *p == '"') {
                        buf_clear(&vbuf);
                        p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                        if (p) {
                            if (vbuf.len == 6 && memcmp(vbuf.data, "claude", 6) == 0) j->agent = EXT_AGENT_CLAUDE;
                            else if (vbuf.len == 2 && memcmp(vbuf.data, "pi", 2) == 0) j->agent = EXT_AGENT_PI;
                            else j->fallback = 1;
                        }
                    } else if (js_key_eq(k, klen, "path") && p < end && *p == '"') {
                        buf_clear(&vbuf);
                        p = js_parse_string(p, end, &vbuf, JS_UTF8_STRICT);
                        if (p) { free(j->path); j->path = br_strndup_safe(vbuf.data, vbuf.len); }
                    } else {
                        p = js_skip_value(p, end, 1);
                    }
                    if (!p) goto err_parse;
                    p = js_skip_ws(p, end);
                    if (p >= end) goto err_parse;
                    if (*p == '}') { p++; break; }
                    if (*p != ',') goto err_parse;
                    p = js_skip_ws(p + 1, end);
                }
            } else if (p < end && *p == '}') {
                p++;
            } else {
                goto err_parse;
            }
            if (j->agent == EXT_AGENT_UNKNOWN || !j->path) j->fallback = 1;

            p = js_skip_ws(p, end);
            if (p >= end) goto err_parse;
            if (*p == ']') { p++; break; }
            if (*p != ',') goto err_parse;
            p++;
        }
    }
    buf_free(&kbuf); buf_free(&vbuf);

    /* LPT schedule: sort largest files first so 8 threads finish with zero tail stragglers */
    size_t *order = NULL;
    if (n_jobs > 1) {
        order = (size_t *)malloc(n_jobs * sizeof(size_t));
        if (order) {
            for (size_t i = 0; i < n_jobs; i++) {
                order[i] = i;
                struct stat st;
                if (!jobs[i].fallback && jobs[i].path && stat(jobs[i].path, &st) == 0 && st.st_size > 0) {
                    jobs[i].file_size = (size_t)st.st_size;
                }
            }
            pthread_mutex_lock(&g_ext_sort_mu);
            g_ext_sort_jobs = jobs;
            qsort(order, n_jobs, sizeof(size_t), cmp_ext_size_desc);
            g_ext_sort_jobs = NULL;
            pthread_mutex_unlock(&g_ext_sort_mu);
        }
    }

    ExtHeadCtx ectx = {jobs, order};
    run_parallel(n_jobs, max_threads, ext_head_work_fn, &ectx);
    free(order);

    Buf out;
    buf_init(&out);
    buf_reserve(&out, n_jobs * 512 + 64);
    buf_push(&out, '[');
    for (size_t i = 0; i < n_jobs; i++) {
        ExtHeadJob *j = &jobs[i];
        if (i > 0) buf_push(&out, ',');
        buf_append_cstr(&out, "{\"id\":");
        buf_append_json_cstr(&out, j->id ? j->id : "");
        if (j->fallback) {
            buf_append_cstr(&out, ",\"fallback\":true,\"error\":false,\"ioError\":false}");
            continue;
        }
        if (j->io_error) {
            buf_append_cstr(&out, ",\"fallback\":false,\"error\":true,\"ioError\":true}");
            continue;
        }
        buf_append_cstr(&out, ",\"fallback\":false,\"error\":false,\"ioError\":false,\"malformedLines\":");
        buf_append_i64(&out, j->malformed_lines);
        buf_append_cstr(&out, ",\"cwd\":");
        buf_append_json_cstr(&out, j->cwd ? j->cwd : "");
        buf_append_cstr(&out, ",\"title\":");
        buf_append_json_cstr(&out, j->title ? j->title : "");
        buf_append_cstr(&out, ",\"sid\":");
        buf_append_json_cstr(&out, j->sid ? j->sid : "");
        buf_append_cstr(&out, ",\"model\":");
        buf_append_json_cstr(&out, j->model ? j->model : "");
        buf_append_cstr(&out, ",\"maxTs\":");
        buf_append_double(&out, j->max_ts);
        buf_append_cstr(&out, ",\"stat\":[");
        buf_append_i64(&out, j->st_dev); buf_push(&out, ',');
        buf_append_u64(&out, j->st_ino); buf_push(&out, ',');
        buf_append_i64(&out, j->st_mtime_ns); buf_push(&out, ',');
        buf_append_i64(&out, j->st_size); buf_push(&out, ',');
        buf_append_i64(&out, j->st_mode);
        buf_append_cstr(&out, "],\"userTexts\":[");
        for (size_t g = 0; g < j->user_texts.len; g++) {
            if (g > 0) buf_push(&out, ',');
            buf_push(&out, '[');
            StrVec *sv = &j->user_texts.groups[g];
            for (size_t k = 0; k < sv->len; k++) {
                if (k > 0) buf_push(&out, ',');
                buf_append_json_cstr(&out, sv->items[k]);
            }
            buf_push(&out, ']');
        }
        buf_append_cstr(&out, "]}");
    }
    buf_push(&out, ']');

    for (size_t i = 0; i < n_jobs; i++) ext_head_job_free(&jobs[i]);
    free(jobs);

    if (out.oom) {
        buf_free(&out);
        return -1;
    }
    *out_json = out.data;
    return 0;

err_parse:
    buf_free(&kbuf); buf_free(&vbuf);
    for (size_t i = 0; i < n_jobs; i++) ext_head_job_free(&jobs[i]);
    free(jobs);
    return -1;
}

/* =========================================================================
 * Kernel 6: br_filter_activity_tails_batch
 * 8-core lock-free tail pread + strict RFC 8259 JSON line validator & compact
 * Trace.feed-compatible event extractor for activity.py:batch_recent_traces.
 * ========================================================================= */

typedef struct {
    char   *id;
    char   *path;
    int64_t req_size;
    int64_t window;

    int     fallback;
    int     io_error;
    int     partial;
    int     had_parse_error;
    Buf     ev_buf; /* serialized JSON array elements: [offset, {compact_event}], ... */
} ActivityTailJob;

static void act_tail_job_free(ActivityTailJob *j) {
    free(j->id);
    free(j->path);
    buf_free(&j->ev_buf);
}

static size_t utf8_prefix_bytes(const char *s, size_t len, size_t max_cps) {
    size_t i = 0, cps = 0;
    while (i < len && cps < max_cps) {
        unsigned char c = (unsigned char)s[i];
        if (c < 0x80) i += 1;
        else if ((c & 0xE0) == 0xC0) i += 2;
        else if ((c & 0xF0) == 0xE0) i += 3;
        else if ((c & 0xF8) == 0xF0) i += 4;
        else i += 1;
        cps++;
    }
    return i <= len ? i : len;
}

/* Parse a JSON value matching activity.py:_output(value) into a compact JSON literal in `out_json`:
 * - string -> JSON string capped at 1800 Unicode codepoints
 * - list -> JSON array of up to 4 {"text": <capped 1200 codepoints>} objects for dict items
 * - null/other -> raw JSON value (or fallback if > 4096 bytes) */
static const char *js_parse_act_output_json(
    const char *p, const char *end, Buf *out_json, int *out_truthy, int *out_fallback, Buf *kbuf, Buf *vbuf
) {
    buf_clear(out_json);
    if (out_truthy) *out_truthy = 0;
    p = js_skip_ws(p, end);
    if (p >= end) return NULL;

    if (*p == '"') {
        buf_clear(vbuf);
        p = js_parse_string(p, end, vbuf, JS_UTF8_STRICT);
        if (!p) return NULL;
        if (vbuf->len > 0) {
            if (out_truthy) *out_truthy = 1;
            size_t cut = utf8_prefix_bytes(vbuf->data, vbuf->len, 1800);
            buf_append_json_str(out_json, vbuf->data, cut);
        } else {
            buf_append(out_json, "\"\"", 2);
        }
        return p;
    }
    if (*p == '[') {
        p = js_skip_ws(p + 1, end);
        if (p < end && *p == ']') {
            buf_append(out_json, "[]", 2);
            return p + 1;
        }
        if (out_truthy) *out_truthy = 1;
        buf_push(out_json, '[');
        size_t idx = 0, emitted = 0;
        Buf txt_b; buf_init(&txt_b);
        for (;;) {
            p = js_skip_ws(p, end);
            if (idx < 4 && p < end && *p == '{') {
                p = js_skip_ws(p + 1, end);
                buf_clear(&txt_b);
                int txt_non_str = 0;
                if (p < end && *p != '}') {
                    for (;;) {
                        const char *k = NULL; size_t klen = 0;
                        p = js_parse_key(p, end, &k, &klen, kbuf, JS_UTF8_STRICT);
                        if (!p) { buf_free(&txt_b); return NULL; }
                        p = js_skip_ws(p, end);
                        if (p >= end || *p != ':') { buf_free(&txt_b); return NULL; }
                        p = js_skip_ws(p + 1, end);
                        if (js_key_eq(k, klen, "text")) {
                            p = js_parse_opt_str_strict(p, end, &txt_b, &txt_non_str, NULL);
                        } else {
                            p = js_skip_value(p, end, 4);
                        }
                        if (!p) { buf_free(&txt_b); return NULL; }
                        p = js_skip_ws(p, end);
                        if (p >= end) { buf_free(&txt_b); return NULL; }
                        if (*p == '}') { p++; break; }
                        if (*p != ',') { buf_free(&txt_b); return NULL; }
                        p = js_skip_ws(p + 1, end);
                    }
                } else if (p < end && *p == '}') {
                    p++;
                } else {
                    buf_free(&txt_b); return NULL;
                }
                if (txt_non_str && out_fallback) *out_fallback = 1;
                if (emitted > 0) buf_push(out_json, ',');
                buf_append_cstr(out_json, "{\"text\":");
                size_t cut = utf8_prefix_bytes(txt_b.data ? txt_b.data : "", txt_b.len, 1200);
                buf_append_json_str(out_json, txt_b.data ? txt_b.data : "", cut);
                buf_push(out_json, '}');
                emitted++;
            } else {
                p = js_skip_value(p, end, 3);
                if (!p) { buf_free(&txt_b); return NULL; }
            }
            idx++;
            p = js_skip_ws(p, end);
            if (p >= end) { buf_free(&txt_b); return NULL; }
            if (*p == ']') { buf_push(out_json, ']'); buf_free(&txt_b); return p + 1; }
            if (*p != ',') { buf_free(&txt_b); return NULL; }
            p++;
        }
    }
    const char *vs = p;
    int tr = 0;
    p = js_parse_truthy(p, end, &tr, JS_UTF8_STRICT);
    if (!p) return NULL;
    if (out_truthy) *out_truthy = tr;
    size_t vlen = (size_t)(p - vs);
    if (vlen <= 4096) {
        buf_append(out_json, vs, vlen);
    } else {
        if (out_fallback) *out_fallback = 1;
        buf_append(out_json, "null", 4);
    }
    return p;
}

/* Parse a tool-call dict (function_call / tool_use / toolCall / PLANNER_RESPONSE tool_calls item)
 * into compact JSON containing ONLY fields read by Trace.feed / _tool: name, type, call_id, id,
 * input (capped 2048 codepoints if string), args.CommandLine (if string). */
static const char *js_parse_act_tool_obj(
    const char *p, const char *end,
    Buf *out_obj, int *out_is_tool_use, int *out_is_tool_result, int *out_fallback,
    Buf *kbuf, Buf *vbuf
) {
    buf_clear(out_obj);
    if (out_is_tool_use) *out_is_tool_use = 0;
    if (out_is_tool_result) *out_is_tool_result = 0;
    p = js_skip_ws(p, end);
    if (p >= end || *p != '{') return NULL;
    p = js_skip_ws(p + 1, end);

    Buf b_name, b_type, b_cid, b_id, b_tuid, b_inp, b_cmd, b_outj;
    buf_init(&b_name); buf_init(&b_type); buf_init(&b_cid); buf_init(&b_id);
    buf_init(&b_tuid); buf_init(&b_inp); buf_init(&b_cmd); buf_init(&b_outj);
    int has_inp_str = 0, has_cmd_str = 0, is_err_true = 0, has_outj = 0;
    int non_str = 0;

    if (p < end && *p != '}') {
        for (;;) {
            const char *k = NULL; size_t klen = 0;
            p = js_parse_key(p, end, &k, &klen, kbuf, JS_UTF8_STRICT);
            if (!p) goto fail;
            p = js_skip_ws(p, end);
            if (p >= end || *p != ':') goto fail;
            p = js_skip_ws(p + 1, end);

            if (js_key_eq(k, klen, "name")) {
                p = js_parse_opt_str_strict(p, end, &b_name, &non_str, NULL);
            } else if (js_key_eq(k, klen, "type")) {
                p = js_parse_opt_str_strict(p, end, &b_type, &non_str, NULL);
            } else if (js_key_eq(k, klen, "call_id")) {
                p = js_parse_opt_str_strict(p, end, &b_cid, &non_str, NULL);
            } else if (js_key_eq(k, klen, "id")) {
                p = js_parse_opt_str_strict(p, end, &b_id, &non_str, NULL);
            } else if (js_key_eq(k, klen, "tool_use_id")) {
                p = js_parse_opt_str_strict(p, end, &b_tuid, &non_str, NULL);
            } else if (js_key_eq(k, klen, "is_error")) {
                is_err_true = (p < end && end - p >= 4 && memcmp(p, "true", 4) == 0);
                p = js_skip_value(p, end, 3);
            } else if (js_key_eq(k, klen, "input")) {
                if (p < end && *p == '"') {
                    buf_clear(&b_inp);
                    p = js_parse_string(p, end, &b_inp, JS_UTF8_STRICT);
                    has_inp_str = 1;
                } else {
                    has_inp_str = 0;
                    p = js_skip_value(p, end, 3);
                }
            } else if (js_key_eq(k, klen, "content")) {
                has_outj = 1;
                p = js_parse_act_output_json(p, end, &b_outj, NULL, out_fallback, kbuf, vbuf);
            } else if (js_key_eq(k, klen, "args") && p < end && *p == '{') {
                p = js_skip_ws(p + 1, end);
                if (p < end && *p != '}') {
                    for (;;) {
                        const char *ak = NULL; size_t aklen = 0;
                        p = js_parse_key(p, end, &ak, &aklen, kbuf, JS_UTF8_STRICT);
                        if (!p) goto fail;
                        p = js_skip_ws(p, end);
                        if (p >= end || *p != ':') goto fail;
                        p = js_skip_ws(p + 1, end);
                        if (js_key_eq(ak, aklen, "CommandLine") && p < end && *p == '"') {
                            buf_clear(&b_cmd);
                            p = js_parse_string(p, end, &b_cmd, JS_UTF8_STRICT);
                            has_cmd_str = 1;
                        } else {
                            p = js_skip_value(p, end, 4);
                        }
                        if (!p) goto fail;
                        p = js_skip_ws(p, end);
                        if (p >= end) goto fail;
                        if (*p == '}') { p++; break; }
                        if (*p != ',') goto fail;
                        p = js_skip_ws(p + 1, end);
                    }
                } else if (p < end && *p == '}') {
                    p++;
                } else {
                    goto fail;
                }
            } else {
                p = js_skip_value(p, end, 3);
            }
            if (!p) goto fail;
            p = js_skip_ws(p, end);
            if (p >= end) goto fail;
            if (*p == '}') { p++; break; }
            if (*p != ',') goto fail;
            p = js_skip_ws(p + 1, end);
        }
    } else if (p < end && *p == '}') {
        p++;
    } else {
        goto fail;
    }

    int is_tu = (b_type.len == 8 && memcmp(b_type.data, "tool_use", 8) == 0) ||
                (b_type.len == 8 && memcmp(b_type.data, "toolCall", 8) == 0);
    int is_tr = (b_type.len == 11 && memcmp(b_type.data, "tool_result", 11) == 0);
    if (out_is_tool_use) *out_is_tool_use = is_tu;
    if (out_is_tool_result) *out_is_tool_result = is_tr;
    if (non_str && out_fallback) *out_fallback = 1;

    buf_push(out_obj, '{');
    int fcnt = 0;
    if (b_type.len > 0) {
        buf_append_cstr(out_obj, "\"type\":"); buf_append_json_str(out_obj, b_type.data, b_type.len); fcnt++;
    }
    if (b_name.len > 0) {
        if (fcnt++) buf_push(out_obj, ',');
        buf_append_cstr(out_obj, "\"name\":"); buf_append_json_str(out_obj, b_name.data, b_name.len);
    }
    if (b_cid.len > 0) {
        if (fcnt++) buf_push(out_obj, ',');
        buf_append_cstr(out_obj, "\"call_id\":"); buf_append_json_str(out_obj, b_cid.data, b_cid.len);
    }
    if (b_id.len > 0) {
        if (fcnt++) buf_push(out_obj, ',');
        buf_append_cstr(out_obj, "\"id\":"); buf_append_json_str(out_obj, b_id.data, b_id.len);
    }
    if (b_tuid.len > 0) {
        if (fcnt++) buf_push(out_obj, ',');
        buf_append_cstr(out_obj, "\"tool_use_id\":"); buf_append_json_str(out_obj, b_tuid.data, b_tuid.len);
    }
    if (is_err_true) {
        if (fcnt++) buf_push(out_obj, ',');
        buf_append_cstr(out_obj, "\"is_error\":true");
    }
    if (has_inp_str && b_name.len == 4 && memcmp(b_name.data, "exec", 4) == 0) {
        if (fcnt++) buf_push(out_obj, ',');
        buf_append_cstr(out_obj, "\"input\":");
        size_t cut = utf8_prefix_bytes(b_inp.data ? b_inp.data : "", b_inp.len, 2048);
        buf_append_json_str(out_obj, b_inp.data ? b_inp.data : "", cut);
    }
    if (has_cmd_str) {
        if (fcnt++) buf_push(out_obj, ',');
        buf_append_cstr(out_obj, "\"args\":{\"CommandLine\":");
        buf_append_json_str(out_obj, b_cmd.data ? b_cmd.data : "", b_cmd.len);
        buf_push(out_obj, '}');
    }
    if (is_tr && has_outj && b_outj.len > 0) {
        if (fcnt++) buf_push(out_obj, ',');
        buf_append_cstr(out_obj, "\"content\":");
        buf_append(out_obj, b_outj.data, b_outj.len);
    }
    buf_push(out_obj, '}');

    buf_free(&b_name); buf_free(&b_type); buf_free(&b_cid); buf_free(&b_id);
    buf_free(&b_tuid); buf_free(&b_inp); buf_free(&b_cmd); buf_free(&b_outj);
    return p;

fail:
    buf_free(&b_name); buf_free(&b_type); buf_free(&b_cid); buf_free(&b_id);
    buf_free(&b_tuid); buf_free(&b_inp); buf_free(&b_cmd); buf_free(&b_outj);
    return NULL;
}

static void act_append_hdr_fields(
    Buf *ev, const Buf *kind_b, const Buf *ts_b, const Buf *ca_b, int has_step, int64_t step_v
) {
    buf_append_cstr(ev, "{\"type\":");
    buf_append_json_str(ev, kind_b->data ? kind_b->data : "", kind_b->len);
    if (ts_b->len > 0) {
        buf_append_cstr(ev, ",\"timestamp\":");
        buf_append_json_str(ev, ts_b->data, ts_b->len);
    }
    if (ca_b->len > 0) {
        buf_append_cstr(ev, ",\"created_at\":");
        buf_append_json_str(ev, ca_b->data, ca_b->len);
    }
    if (has_step) {
        buf_append_cstr(ev, ",\"step_index\":");
        buf_append_i64(ev, step_v);
    }
}

static void process_one_activity_tail(ActivityTailJob *job, SlrArena *arena) {
    if (!job->path) { job->io_error = 1; return; }
    int fd = open(job->path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) { job->io_error = 1; return; }
    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size < 0) {
        close(fd);
        job->io_error = 1;
        return;
    }
    int64_t fsize = (job->req_size >= 0) ? job->req_size : (int64_t)st.st_size;
    int64_t win = (job->window > 0) ? job->window : (512 * 1024);
    job->partial = (fsize > win) ? 1 : 0;

    int64_t read_off = (fsize > win) ? (fsize - win) : 0;
    size_t to_read = (fsize > win) ? (size_t)win : (size_t)fsize;
    if (to_read == 0) { close(fd); return; }

    if (arena->cap < to_read || !arena->buf) {
        char *nb = (char *)realloc(arena->buf, to_read);
        if (!nb) { close(fd); job->io_error = 1; return; }
        arena->buf = nb;
        arena->cap = to_read;
    }
    char *raw = arena->buf;
    size_t got = 0;
    while (got < to_read) {
        ssize_t n = pread(fd, raw + got, to_read - got, (off_t)(read_off + (int64_t)got));
        if (n < 0) {
            if (errno == EINTR) continue;
            close(fd);
            job->io_error = 1;
            return;
        }
        if (n == 0) break;
        got += (size_t)n;
    }
    close(fd);

    const char *cur = raw;
    const char *buf_end = raw + got;
    int64_t cur_off = read_off;
    if (fsize > win) {
        const char *nl = (const char *)memchr(raw, '\n', got);
        if (!nl) return;
        size_t skip = (size_t)(nl - raw) + 1;
        cur = raw + skip;
        cur_off = read_off + (int64_t)skip;
    }

    Buf kbuf, vbuf, kind_b, ts_b, ca_b, call_id_b, status_b, err_j, content_j;
    Buf pl_type, pl_name, pl_cid, pl_id, pl_status, pl_role, pl_phase, pl_inp, pl_outj, pl_msgj;
    Buf tc_arr, msg_role, msg_sr, msg_sr2, msg_tcid, msg_tname, msg_outj, msg_blocks, tmp_obj, ev_json;
    buf_init(&kbuf); buf_init(&vbuf); buf_init(&kind_b); buf_init(&ts_b); buf_init(&ca_b);
    buf_init(&call_id_b); buf_init(&status_b); buf_init(&err_j); buf_init(&content_j);
    buf_init(&pl_type); buf_init(&pl_name); buf_init(&pl_cid); buf_init(&pl_id);
    buf_init(&pl_status); buf_init(&pl_role); buf_init(&pl_phase); buf_init(&pl_inp);
    buf_init(&pl_outj); buf_init(&pl_msgj);
    buf_init(&tc_arr); buf_init(&msg_role); buf_init(&msg_sr); buf_init(&msg_sr2);
    buf_init(&msg_tcid); buf_init(&msg_tname); buf_init(&msg_outj); buf_init(&msg_blocks);
    buf_init(&tmp_obj); buf_init(&ev_json);

    while (cur < buf_end) {
        const char *lstart = cur;
        const char *p_scan = cur;
        while (p_scan < buf_end && *p_scan != '\n' && *p_scan != '\r') p_scan++;
        const char *lend = p_scan;
        if (p_scan < buf_end) {
            if (*p_scan == '\r') {
                p_scan++;
                if (p_scan < buf_end && *p_scan == '\n') p_scan++;
            } else {
                p_scan++;
            }
        }
        size_t full_llen = (size_t)(p_scan - lstart);
        size_t trim_llen = (size_t)(lend - lstart);
        int64_t line_off = cur_off;
        cur = p_scan;
        cur_off += (int64_t)full_llen;

        const char *jp = js_skip_ws(lstart, lend);
        if (jp >= lend) {
            job->had_parse_error = 1;
            continue;
        }
        if (*jp != '{') {
            const char *after = js_skip_value(jp, lend, 0);
            if (!after || js_skip_ws(after, lend) != lend) job->had_parse_error = 1;
            continue;
        }

        buf_clear(&kind_b); buf_clear(&ts_b); buf_clear(&ca_b);
        buf_clear(&call_id_b); buf_clear(&status_b); buf_clear(&err_j); buf_clear(&content_j);
        buf_clear(&pl_type); buf_clear(&pl_name); buf_clear(&pl_cid); buf_clear(&pl_id);
        buf_clear(&pl_status); buf_clear(&pl_role); buf_clear(&pl_phase); buf_clear(&pl_inp);
        buf_clear(&pl_outj); buf_clear(&pl_msgj);
        buf_clear(&tc_arr); buf_clear(&msg_role); buf_clear(&msg_sr); buf_clear(&msg_sr2);
        buf_clear(&msg_tcid); buf_clear(&msg_tname); buf_clear(&msg_outj); buf_clear(&msg_blocks);

        int has_type = 0, has_step = 0, has_exit = 0, has_pl = 0, has_msg = 0;
        int64_t step_v = 0, exit_v = 0;
        int content_truthy = 0, err_truthy = 0, pl_inp_str = 0, msg_is_err_true = 0;
        int tc_count = 0, msg_blk_count = 0, line_fb = 0, non_str = 0;
        int valid = 1;

        const char *p = js_skip_ws(jp + 1, lend);
        if (p < lend && *p != '}') {
            for (;;) {
                const char *k = NULL; size_t klen = 0;
                p = js_parse_key(p, lend, &k, &klen, &kbuf, JS_UTF8_STRICT);
                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, lend);
                if (p >= lend || *p != ':') { valid = 0; break; }
                p = js_skip_ws(p + 1, lend);

                if (js_key_eq(k, klen, "type")) {
                    has_type = 1;
                    buf_clear(&kind_b);
                    if (p < lend && *p == '"') p = js_parse_string(p, lend, &kind_b, JS_UTF8_STRICT);
                    else p = js_skip_value(p, lend, 1);
                } else if (js_key_eq(k, klen, "timestamp")) {
                    buf_clear(&ts_b);
                    if (p < lend && *p == '"') p = js_parse_string(p, lend, &ts_b, JS_UTF8_STRICT);
                    else p = js_skip_value(p, lend, 1);
                } else if (js_key_eq(k, klen, "created_at")) {
                    buf_clear(&ca_b);
                    if (p < lend && *p == '"') p = js_parse_string(p, lend, &ca_b, JS_UTF8_STRICT);
                    else p = js_skip_value(p, lend, 1);
                } else if (js_key_eq(k, klen, "step_index")) {
                    int si_ok = 0;
                    p = js_parse_int_like(p, lend, &step_v, &si_ok, JS_UTF8_STRICT);
                    if (p && si_ok) has_step = 1;
                } else if (js_key_eq(k, klen, "exit_code")) {
                    int ei_ok = 0;
                    p = js_parse_int_like(p, lend, &exit_v, &ei_ok, JS_UTF8_STRICT);
                    if (p && ei_ok) has_exit = 1;
                } else if (js_key_eq(k, klen, "call_id")) {
                    p = js_parse_opt_str_strict(p, lend, &call_id_b, &non_str, NULL);
                } else if (js_key_eq(k, klen, "status")) {
                    p = js_parse_opt_str_strict(p, lend, &status_b, NULL, NULL);
                } else if (js_key_eq(k, klen, "error")) {
                    p = js_parse_act_output_json(p, lend, &err_j, &err_truthy, &line_fb, &kbuf, &vbuf);
                } else if (js_key_eq(k, klen, "content")) {
                    if (has_type && kind_b.len == 16 && memcmp(kind_b.data, "PLANNER_RESPONSE", 16) == 0) {
                        p = js_parse_truthy(p, lend, &content_truthy, JS_UTF8_STRICT);
                    } else if (has_type && !(kind_b.len == 7 && memcmp(kind_b.data, "GENERIC", 7) == 0) &&
                               !(kind_b.len == 13 && memcmp(kind_b.data, "ERROR_MESSAGE", 13) == 0) &&
                               !(kind_b.len == 11 && memcmp(kind_b.data, "TOOL_RESULT", 11) == 0) &&
                               !(kind_b.len == 14 && memcmp(kind_b.data, "COMMAND_RESULT", 14) == 0)) {
                        p = js_skip_value(p, lend, 1);
                    } else {
                        p = js_parse_act_output_json(p, lend, &content_j, &content_truthy, &line_fb, &kbuf, &vbuf);
                    }
                } else if (js_key_eq(k, klen, "tool_calls") && p < lend && *p == '[') {
                    buf_clear(&tc_arr);
                    tc_count = 0;
                    p = js_skip_ws(p + 1, lend);
                    if (p < lend && *p == ']') {
                        p++;
                    } else {
                        for (;;) {
                            p = js_skip_ws(p, lend);
                            if (p < lend && *p == '{') {
                                p = js_parse_act_tool_obj(p, lend, &tmp_obj, NULL, NULL, &line_fb, &kbuf, &vbuf);
                                if (!p) { valid = 0; break; }
                                if (tc_count > 0) buf_push(&tc_arr, ',');
                                buf_append(&tc_arr, tmp_obj.data, tmp_obj.len);
                                tc_count++;
                            } else {
                                p = js_skip_value(p, lend, 2);
                                if (!p) { valid = 0; break; }
                            }
                            p = js_skip_ws(p, lend);
                            if (p >= lend) { valid = 0; break; }
                            if (*p == ']') { p++; break; }
                            if (*p != ',') { valid = 0; break; }
                            p++;
                        }
                    }
                } else if (js_key_eq(k, klen, "payload") && p < lend && *p == '{') {
                    int skip_pl = (has_type &&
                                   !(kind_b.len == 13 && memcmp(kind_b.data, "response_item", 13) == 0) &&
                                   !(kind_b.len == 9  && memcmp(kind_b.data, "event_msg", 9) == 0));
                    if (skip_pl) {
                        p = js_skip_value(p, lend, 1);
                    } else {
                        has_pl = 1;
                        buf_clear(&pl_type); buf_clear(&pl_name); buf_clear(&pl_cid); buf_clear(&pl_id);
                        buf_clear(&pl_status); buf_clear(&pl_role); buf_clear(&pl_phase);
                        buf_clear(&pl_inp); buf_clear(&pl_outj); buf_clear(&pl_msgj);
                        pl_inp_str = 0;
                        int has_pt = 0;
                        p = js_skip_ws(p + 1, lend);
                        if (p < lend && *p != '}') {
                            for (;;) {
                                const char *pk = NULL; size_t pklen = 0;
                                p = js_parse_key(p, lend, &pk, &pklen, &kbuf, JS_UTF8_STRICT);
                                if (!p) { valid = 0; break; }
                                p = js_skip_ws(p, lend);
                                if (p >= lend || *p != ':') { valid = 0; break; }
                                p = js_skip_ws(p + 1, lend);

                                if (js_key_eq(pk, pklen, "type")) {
                                    has_pt = 1;
                                    buf_clear(&pl_type);
                                    if (p < lend && *p == '"') p = js_parse_string(p, lend, &pl_type, JS_UTF8_STRICT);
                                    else p = js_skip_value(p, lend, 2);
                                } else if (js_key_eq(pk, pklen, "name")) {
                                    p = js_parse_opt_str_strict(p, lend, &pl_name, &non_str, NULL);
                                } else if (js_key_eq(pk, pklen, "call_id")) {
                                    p = js_parse_opt_str_strict(p, lend, &pl_cid, &non_str, NULL);
                                } else if (js_key_eq(pk, pklen, "id")) {
                                    p = js_parse_opt_str_strict(p, lend, &pl_id, &non_str, NULL);
                                } else if (js_key_eq(pk, pklen, "status")) {
                                    p = js_parse_opt_str_strict(p, lend, &pl_status, NULL, NULL);
                                } else if (js_key_eq(pk, pklen, "role")) {
                                    p = js_parse_opt_str_strict(p, lend, &pl_role, NULL, NULL);
                                } else if (js_key_eq(pk, pklen, "phase")) {
                                    p = js_parse_opt_str_strict(p, lend, &pl_phase, NULL, NULL);
                                } else if (js_key_eq(pk, pklen, "input")) {
                                    if (p < lend && *p == '"') {
                                        buf_clear(&pl_inp);
                                        p = js_parse_string(p, lend, &pl_inp, JS_UTF8_STRICT);
                                        pl_inp_str = 1;
                                    } else {
                                        p = js_skip_value(p, lend, 2);
                                    }
                                } else if (js_key_eq(pk, pklen, "output")) {
                                    if (has_pt &&
                                        !(pl_type.len == 20 && memcmp(pl_type.data, "function_call_output", 20) == 0) &&
                                        !(pl_type.len == 23 && memcmp(pl_type.data, "custom_tool_call_output", 23) == 0) &&
                                        !(pl_type.len == 23 && memcmp(pl_type.data, "local_shell_call_output", 23) == 0)) {
                                        p = js_skip_value(p, lend, 2);
                                    } else {
                                        p = js_parse_act_output_json(p, lend, &pl_outj, NULL, &line_fb, &kbuf, &vbuf);
                                    }
                                } else if (js_key_eq(pk, pklen, "message")) {
                                    if (has_pt && !(pl_type.len == 5 && memcmp(pl_type.data, "error", 5) == 0)) {
                                        p = js_skip_value(p, lend, 2);
                                    } else {
                                        p = js_parse_act_output_json(p, lend, &pl_msgj, NULL, &line_fb, &kbuf, &vbuf);
                                    }
                                } else {
                                    p = js_skip_value(p, lend, 2);
                                }
                                if (!p) { valid = 0; break; }
                                p = js_skip_ws(p, lend);
                                if (p >= lend) { valid = 0; break; }
                                if (*p == '}') { p++; break; }
                                if (*p != ',') { valid = 0; break; }
                                p = js_skip_ws(p + 1, lend);
                            }
                        } else if (p < lend && *p == '}') {
                            p++;
                        } else {
                            valid = 0;
                        }
                    }
                } else if (js_key_eq(k, klen, "message") && p < lend && *p == '{') {
                    int skip_m = (has_type &&
                                  !(kind_b.len == 7 && memcmp(kind_b.data, "message", 7) == 0) &&
                                  !(kind_b.len == 4 && memcmp(kind_b.data, "user", 4) == 0) &&
                                  !(kind_b.len == 9 && memcmp(kind_b.data, "assistant", 9) == 0));
                    if (skip_m) {
                        p = js_skip_value(p, lend, 1);
                    } else {
                        has_msg = 1;
                        buf_clear(&msg_role); buf_clear(&msg_sr); buf_clear(&msg_sr2);
                        buf_clear(&msg_tcid); buf_clear(&msg_tname); buf_clear(&msg_outj); buf_clear(&msg_blocks);
                        msg_is_err_true = 0; msg_blk_count = 0;
                        int has_mr = 0;
                        p = js_skip_ws(p + 1, lend);
                        if (p < lend && *p != '}') {
                            for (;;) {
                                const char *mk = NULL; size_t mklen = 0;
                                p = js_parse_key(p, lend, &mk, &mklen, &kbuf, JS_UTF8_STRICT);
                                if (!p) { valid = 0; break; }
                                p = js_skip_ws(p, lend);
                                if (p >= lend || *p != ':') { valid = 0; break; }
                                p = js_skip_ws(p + 1, lend);

                                if (js_key_eq(mk, mklen, "role")) {
                                    has_mr = 1;
                                    p = js_parse_opt_str_strict(p, lend, &msg_role, NULL, NULL);
                                } else if (js_key_eq(mk, mklen, "stop_reason")) {
                                    p = js_parse_opt_str_strict(p, lend, &msg_sr, NULL, NULL);
                                } else if (js_key_eq(mk, mklen, "stopReason")) {
                                    p = js_parse_opt_str_strict(p, lend, &msg_sr2, NULL, NULL);
                                } else if (js_key_eq(mk, mklen, "toolCallId")) {
                                    p = js_parse_opt_str_strict(p, lend, &msg_tcid, &non_str, NULL);
                                } else if (js_key_eq(mk, mklen, "toolName")) {
                                    p = js_parse_opt_str_strict(p, lend, &msg_tname, &non_str, NULL);
                                } else if (js_key_eq(mk, mklen, "isError")) {
                                    msg_is_err_true = (p < lend && lend - p >= 4 && memcmp(p, "true", 4) == 0);
                                    p = js_skip_value(p, lend, 2);
                                } else if (js_key_eq(mk, mklen, "content")) {
                                    if (has_mr && msg_role.len == 10 && memcmp(msg_role.data, "toolResult", 10) == 0) {
                                        p = js_parse_act_output_json(p, lend, &msg_outj, NULL, &line_fb, &kbuf, &vbuf);
                                    } else if (p < lend && *p == '[') {
                                        if (!has_mr) {
                                            /* Role could still be toolResult later in object: parse both blocks & fallback if toolResult */
                                            const char *cs_save = p;
                                            buf_clear(&msg_blocks); msg_blk_count = 0;
                                            p = js_skip_ws(p + 1, lend);
                                            if (p < lend && *p == ']') {
                                                p++;
                                            } else {
                                                for (;;) {
                                                    p = js_skip_ws(p, lend);
                                                    if (p < lend && *p == '{') {
                                                        int is_tu = 0, is_tr = 0;
                                                        p = js_parse_act_tool_obj(p, lend, &tmp_obj, &is_tu, &is_tr, &line_fb, &kbuf, &vbuf);
                                                        if (!p) { valid = 0; break; }
                                                        if (is_tu || is_tr) {
                                                            if (msg_blk_count > 0) buf_push(&msg_blocks, ',');
                                                            buf_append(&msg_blocks, tmp_obj.data, tmp_obj.len);
                                                            msg_blk_count++;
                                                        }
                                                    } else {
                                                        p = js_skip_value(p, lend, 3);
                                                        if (!p) { valid = 0; break; }
                                                    }
                                                    p = js_skip_ws(p, lend);
                                                    if (p >= lend) { valid = 0; break; }
                                                    if (*p == ']') { p++; break; }
                                                    if (*p != ',') { valid = 0; break; }
                                                    p++;
                                                }
                                            }
                                            if (valid) {
                                                /* Save compact output too just in case role=="toolResult" appears after content */
                                                (void)js_parse_act_output_json(cs_save, lend, &msg_outj, NULL, &line_fb, &kbuf, &vbuf);
                                            }
                                        } else {
                                            buf_clear(&msg_blocks); msg_blk_count = 0;
                                            p = js_skip_ws(p + 1, lend);
                                            if (p < lend && *p == ']') {
                                                p++;
                                            } else {
                                                for (;;) {
                                                    p = js_skip_ws(p, lend);
                                                    if (p < lend && *p == '{') {
                                                        int is_tu = 0, is_tr = 0;
                                                        p = js_parse_act_tool_obj(p, lend, &tmp_obj, &is_tu, &is_tr, &line_fb, &kbuf, &vbuf);
                                                        if (!p) { valid = 0; break; }
                                                        if (is_tu || is_tr) {
                                                            if (msg_blk_count > 0) buf_push(&msg_blocks, ',');
                                                            buf_append(&msg_blocks, tmp_obj.data, tmp_obj.len);
                                                            msg_blk_count++;
                                                        }
                                                    } else {
                                                        p = js_skip_value(p, lend, 3);
                                                        if (!p) { valid = 0; break; }
                                                    }
                                                    p = js_skip_ws(p, lend);
                                                    if (p >= lend) { valid = 0; break; }
                                                    if (*p == ']') { p++; break; }
                                                    if (*p != ',') { valid = 0; break; }
                                                    p++;
                                                }
                                            }
                                        }
                                    } else {
                                        if (!has_mr) {
                                            p = js_parse_act_output_json(p, lend, &msg_outj, NULL, &line_fb, &kbuf, &vbuf);
                                        } else {
                                            p = js_skip_value(p, lend, 2);
                                        }
                                    }
                                } else {
                                    p = js_skip_value(p, lend, 2);
                                }
                                if (!p) { valid = 0; break; }
                                p = js_skip_ws(p, lend);
                                if (p >= lend) { valid = 0; break; }
                                if (*p == '}') { p++; break; }
                                if (*p != ',') { valid = 0; break; }
                                p = js_skip_ws(p + 1, lend);
                            }
                        } else if (p < lend && *p == '}') {
                            p++;
                        } else {
                            valid = 0;
                        }
                    }
                } else {
                    p = js_skip_value(p, lend, 1);
                }

                if (!p) { valid = 0; break; }
                p = js_skip_ws(p, lend);
                if (p >= lend) { valid = 0; break; }
                if (*p == '}') { p++; break; }
                if (*p != ',') { valid = 0; break; }
                p = js_skip_ws(p + 1, lend);
            }
        } else if (p < lend && *p == '}') {
            p++;
        } else {
            valid = 0;
        }

        if (!valid || js_skip_ws(p, lend) != lend) {
            if (memmem(lstart, trim_llen, "NaN", 3) != NULL || memmem(lstart, trim_llen, "Infinity", 8) != NULL) {
                job->fallback = 1;
                break;
            }
            job->had_parse_error = 1;
            continue;
        }
        if (line_fb || non_str) {
            job->fallback = 1;
            break;
        }

        /* Emit compact Trace.feed-compatible JSON event ONLY when Trace.feed does non-trivial work! */
        buf_clear(&ev_json);
        const char *ks = kind_b.data ? kind_b.data : "";
        size_t kl = kind_b.len;
        const char *ps = pl_type.data ? pl_type.data : "";
        size_t pll = pl_type.len;

        if (kl == 13 && memcmp(ks, "response_item", 13) == 0 && has_pl) {
            if ((pll == 13 && memcmp(ps, "function_call", 13) == 0) ||
                (pll == 16 && memcmp(ps, "custom_tool_call", 16) == 0) ||
                (pll == 16 && memcmp(ps, "local_shell_call", 16) == 0)) {
                act_append_hdr_fields(&ev_json, &kind_b, &ts_b, &ca_b, has_step, step_v);
                buf_append_cstr(&ev_json, ",\"payload\":{\"type\":");
                buf_append_json_str(&ev_json, ps, pll);
                if (pl_name.len > 0) { buf_append_cstr(&ev_json, ",\"name\":"); buf_append_json_str(&ev_json, pl_name.data, pl_name.len); }
                if (pl_cid.len > 0) { buf_append_cstr(&ev_json, ",\"call_id\":"); buf_append_json_str(&ev_json, pl_cid.data, pl_cid.len); }
                if (pl_id.len > 0) { buf_append_cstr(&ev_json, ",\"id\":"); buf_append_json_str(&ev_json, pl_id.data, pl_id.len); }
                if (pl_inp_str && pl_name.len == 4 && memcmp(pl_name.data, "exec", 4) == 0) {
                    buf_append_cstr(&ev_json, ",\"input\":");
                    size_t cut = utf8_prefix_bytes(pl_inp.data ? pl_inp.data : "", pl_inp.len, 2048);
                    buf_append_json_str(&ev_json, pl_inp.data ? pl_inp.data : "", cut);
                }
                buf_append_cstr(&ev_json, "}}");
            } else if ((pll == 20 && memcmp(ps, "function_call_output", 20) == 0) ||
                       (pll == 23 && memcmp(ps, "custom_tool_call_output", 23) == 0) ||
                       (pll == 23 && memcmp(ps, "local_shell_call_output", 23) == 0)) {
                act_append_hdr_fields(&ev_json, &kind_b, &ts_b, &ca_b, has_step, step_v);
                buf_append_cstr(&ev_json, ",\"payload\":{\"type\":");
                buf_append_json_str(&ev_json, ps, pll);
                if (pl_cid.len > 0) { buf_append_cstr(&ev_json, ",\"call_id\":"); buf_append_json_str(&ev_json, pl_cid.data, pl_cid.len); }
                if (pl_status.len > 0) { buf_append_cstr(&ev_json, ",\"status\":"); buf_append_json_str(&ev_json, pl_status.data, pl_status.len); }
                if (pl_outj.len > 0) { buf_append_cstr(&ev_json, ",\"output\":"); buf_append(&ev_json, pl_outj.data, pl_outj.len); }
                buf_append_cstr(&ev_json, "}}");
            } else if (pll == 7 && memcmp(ps, "message", 7) == 0 &&
                       pl_role.len == 9 && memcmp(pl_role.data, "assistant", 9) == 0 &&
                       pl_phase.len == 12 && memcmp(pl_phase.data, "final_answer", 12) == 0) {
                buf_append_cstr(&ev_json, "{\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"phase\":\"final_answer\"}}");
            }
        } else if (kl == 9 && memcmp(ks, "event_msg", 9) == 0 && has_pl) {
            if ((pll == 12 && memcmp(ps, "turn_aborted", 12) == 0) ||
                (pll == 12 && memcmp(ps, "task_aborted", 12) == 0) ||
                (pll == 13 && memcmp(ps, "task_complete", 13) == 0) ||
                (pll == 12 && memcmp(ps, "task_started", 12) == 0) ||
                (pll == 12 && memcmp(ps, "user_message", 12) == 0)) {
                buf_append_cstr(&ev_json, "{\"type\":\"event_msg\",\"payload\":{\"type\":");
                buf_append_json_str(&ev_json, ps, pll);
                buf_append_cstr(&ev_json, "}}");
            } else if (pll == 5 && memcmp(ps, "error", 5) == 0) {
                act_append_hdr_fields(&ev_json, &kind_b, &ts_b, &ca_b, has_step, step_v);
                buf_append_cstr(&ev_json, ",\"payload\":{\"type\":\"error\"");
                if (pl_msgj.len > 0) { buf_append_cstr(&ev_json, ",\"message\":"); buf_append(&ev_json, pl_msgj.data, pl_msgj.len); }
                buf_append_cstr(&ev_json, "}}");
            }
        } else if (kl == 16 && memcmp(ks, "PLANNER_RESPONSE", 16) == 0) {
            if (tc_count > 0) {
                act_append_hdr_fields(&ev_json, &kind_b, &ts_b, &ca_b, has_step, step_v);
                buf_append_cstr(&ev_json, ",\"tool_calls\":[");
                buf_append(&ev_json, tc_arr.data, tc_arr.len);
                buf_append_cstr(&ev_json, "]}");
            } else if (content_truthy) {
                buf_append_cstr(&ev_json, "{\"type\":\"PLANNER_RESPONSE\",\"content\":\"1\"}");
            } else {
                /* Even empty PLANNER_RESPONSE resets self.command = None in Trace.feed! */
                buf_append_cstr(&ev_json, "{\"type\":\"PLANNER_RESPONSE\"}");
            }
        } else if (kl == 10 && memcmp(ks, "USER_INPUT", 10) == 0) {
            buf_append_cstr(&ev_json, "{\"type\":\"USER_INPUT\"}");
        } else if ((kl == 7  && memcmp(ks, "GENERIC", 7) == 0) ||
                   (kl == 13 && memcmp(ks, "ERROR_MESSAGE", 13) == 0) ||
                   (kl == 11 && memcmp(ks, "TOOL_RESULT", 11) == 0) ||
                   (kl == 14 && memcmp(ks, "COMMAND_RESULT", 14) == 0)) {
            act_append_hdr_fields(&ev_json, &kind_b, &ts_b, &ca_b, has_step, step_v);
            if (call_id_b.len > 0) { buf_append_cstr(&ev_json, ",\"call_id\":"); buf_append_json_str(&ev_json, call_id_b.data, call_id_b.len); }
            if (has_exit) { buf_append_cstr(&ev_json, ",\"exit_code\":"); buf_append_i64(&ev_json, exit_v); }
            if (status_b.len > 0) { buf_append_cstr(&ev_json, ",\"status\":"); buf_append_json_str(&ev_json, status_b.data, status_b.len); }
            if (err_truthy && err_j.len > 0) {
                buf_append_cstr(&ev_json, ",\"error\":"); buf_append(&ev_json, err_j.data, err_j.len);
            } else if (content_truthy && content_j.len > 0) {
                buf_append_cstr(&ev_json, ",\"content\":"); buf_append(&ev_json, content_j.data, content_j.len);
            }
            buf_push(&ev_json, '}');
        } else if (((kl == 7 && memcmp(ks, "message", 7) == 0) ||
                    (kl == 4 && memcmp(ks, "user", 4) == 0) ||
                    (kl == 9 && memcmp(ks, "assistant", 9) == 0)) && has_msg) {
            int is_tr_role = (msg_role.len == 10 && memcmp(msg_role.data, "toolResult", 10) == 0);
            int is_end_turn = (msg_sr.len == 8 && memcmp(msg_sr.data, "end_turn", 8) == 0) ||
                              (msg_sr2.len == 4 && memcmp(msg_sr2.data, "stop", 4) == 0);
            if (is_tr_role) {
                act_append_hdr_fields(&ev_json, &kind_b, &ts_b, &ca_b, has_step, step_v);
                buf_append_cstr(&ev_json, ",\"message\":{\"role\":\"toolResult\"");
                if (msg_tcid.len > 0) { buf_append_cstr(&ev_json, ",\"toolCallId\":"); buf_append_json_str(&ev_json, msg_tcid.data, msg_tcid.len); }
                if (msg_tname.len > 0) { buf_append_cstr(&ev_json, ",\"toolName\":"); buf_append_json_str(&ev_json, msg_tname.data, msg_tname.len); }
                if (msg_is_err_true) buf_append_cstr(&ev_json, ",\"isError\":true");
                if (msg_outj.len > 0) { buf_append_cstr(&ev_json, ",\"content\":"); buf_append(&ev_json, msg_outj.data, msg_outj.len); }
                buf_append_cstr(&ev_json, "}}");
            } else if (is_end_turn || msg_blk_count > 0) {
                act_append_hdr_fields(&ev_json, &kind_b, &ts_b, &ca_b, has_step, step_v);
                buf_append_cstr(&ev_json, ",\"message\":{");
                int mf = 0;
                if (msg_role.len > 0) { buf_append_cstr(&ev_json, "\"role\":"); buf_append_json_str(&ev_json, msg_role.data, msg_role.len); mf++; }
                if (msg_sr.len == 8 && memcmp(msg_sr.data, "end_turn", 8) == 0) {
                    if (mf++) buf_push(&ev_json, ',');
                    buf_append_cstr(&ev_json, "\"stop_reason\":\"end_turn\"");
                }
                if (msg_sr2.len == 4 && memcmp(msg_sr2.data, "stop", 4) == 0) {
                    if (mf++) buf_push(&ev_json, ',');
                    buf_append_cstr(&ev_json, "\"stopReason\":\"stop\"");
                }
                if (msg_blk_count > 0) {
                    if (mf++) buf_push(&ev_json, ',');
                    buf_append_cstr(&ev_json, "\"content\":[");
                    buf_append(&ev_json, msg_blocks.data, msg_blocks.len);
                    buf_push(&ev_json, ']');
                }
                buf_append_cstr(&ev_json, "}}");
            }
        }

        if (ev_json.len > 0) {
            if (job->ev_buf.len > 0) buf_push(&job->ev_buf, ',');
            buf_push(&job->ev_buf, '[');
            buf_append_i64(&job->ev_buf, line_off);
            buf_push(&job->ev_buf, ',');
            buf_append(&job->ev_buf, ev_json.data, ev_json.len);
            buf_push(&job->ev_buf, ']');
        }
    }

    buf_free(&kbuf); buf_free(&vbuf); buf_free(&kind_b); buf_free(&ts_b); buf_free(&ca_b);
    buf_free(&call_id_b); buf_free(&status_b); buf_free(&err_j); buf_free(&content_j);
    buf_free(&pl_type); buf_free(&pl_name); buf_free(&pl_cid); buf_free(&pl_id);
    buf_free(&pl_status); buf_free(&pl_role); buf_free(&pl_phase); buf_free(&pl_inp);
    buf_free(&pl_outj); buf_free(&pl_msgj);
    buf_free(&tc_arr); buf_free(&msg_role); buf_free(&msg_sr); buf_free(&msg_sr2);
    buf_free(&msg_tcid); buf_free(&msg_tname); buf_free(&msg_outj); buf_free(&msg_blocks);
    buf_free(&tmp_obj); buf_free(&ev_json);
}

static void act_tail_work_fn(size_t idx, void *vctx, SlrArena *arena) {
    ActivityTailJob *jobs = (ActivityTailJob *)vctx;
    process_one_activity_tail(&jobs[idx], arena);
}

BR_EXPORT int br_filter_activity_tails_batch(const char *req_json, int max_threads, char **out_json) {
    if (!req_json || !out_json) return -1;
    *out_json = NULL;

    const char *p = req_json;
    const char *end = req_json + strlen(req_json);
    p = js_skip_ws(p, end);
    if (p >= end) return -1;

    int64_t def_window = 512 * 1024;
    ActivityTailJob *jobs = NULL;
    size_t n_jobs = 0, cap_jobs = 0;
    Buf kbuf, vbuf;
    buf_init(&kbuf); buf_init(&vbuf);

    const char *arr_p = NULL;
    if (*p == '[') {
        arr_p = p;
    } else if (*p == '{') {
        p = js_skip_ws(p + 1, end);
        if (p < end && *p != '}') {
            for (;;) {
                const char *k = NULL; size_t klen = 0;
                p = js_parse_key(p, end, &k, &klen, &kbuf, JS_UTF8_STRICT);
                if (!p) goto err_parse;
                p = js_skip_ws(p, end);
                if (p >= end || *p != ':') goto err_parse;
                p = js_skip_ws(p + 1, end);
                if (js_key_eq(k, klen, "window")) {
                    p = js_parse_int_like(p, end, &def_window, NULL, JS_UTF8_STRICT);
                } else if (js_key_eq(k, klen, "entries") && p < end && *p == '[') {
                    arr_p = p;
                    p = js_skip_value(p, end, 1);
                } else {
                    p = js_skip_value(p, end, 1);
                }
                if (!p) goto err_parse;
                p = js_skip_ws(p, end);
                if (p >= end) goto err_parse;
                if (*p == '}') { p++; break; }
                if (*p != ',') goto err_parse;
                p = js_skip_ws(p + 1, end);
            }
        }
    } else {
        goto err_parse;
    }

    if (arr_p) {
        const char *ap = js_skip_ws(arr_p + 1, end);
        if (ap < end && *ap != ']') {
            for (;;) {
                ap = js_skip_ws(ap, end);
                if (ap >= end || *ap != '{') goto err_parse;
                ap = js_skip_ws(ap + 1, end);

                if (n_jobs == cap_jobs) {
                    size_t nc = cap_jobs ? cap_jobs * 2 : 32;
                    ActivityTailJob *nj = (ActivityTailJob *)realloc(jobs, nc * sizeof(ActivityTailJob));
                    if (!nj) goto err_parse;
                    jobs = nj; cap_jobs = nc;
                }
                ActivityTailJob *j = &jobs[n_jobs++];
                memset(j, 0, sizeof(*j));
                j->req_size = -1;
                j->window = def_window;
                buf_init(&j->ev_buf);

                if (ap < end && *ap != '}') {
                    for (;;) {
                        const char *k = NULL; size_t klen = 0;
                        ap = js_parse_key(ap, end, &k, &klen, &kbuf, JS_UTF8_STRICT);
                        if (!ap) goto err_parse;
                        ap = js_skip_ws(ap, end);
                        if (ap >= end || *ap != ':') goto err_parse;
                        ap = js_skip_ws(ap + 1, end);

                        if (js_key_eq(k, klen, "id") && ap < end && *ap == '"') {
                            buf_clear(&vbuf); ap = js_parse_string(ap, end, &vbuf, JS_UTF8_STRICT);
                            if (ap) { free(j->id); j->id = br_strndup_safe(vbuf.data, vbuf.len); }
                        } else if (js_key_eq(k, klen, "path") && ap < end && *ap == '"') {
                            buf_clear(&vbuf); ap = js_parse_string(ap, end, &vbuf, JS_UTF8_STRICT);
                            if (ap) { free(j->path); j->path = br_strndup_safe(vbuf.data, vbuf.len); }
                        } else if (js_key_eq(k, klen, "size")) {
                            ap = js_parse_int_like(ap, end, &j->req_size, NULL, JS_UTF8_STRICT);
                        } else if (js_key_eq(k, klen, "window")) {
                            ap = js_parse_int_like(ap, end, &j->window, NULL, JS_UTF8_STRICT);
                        } else {
                            ap = js_skip_value(ap, end, 2);
                        }
                        if (!ap) goto err_parse;
                        ap = js_skip_ws(ap, end);
                        if (ap >= end) goto err_parse;
                        if (*ap == '}') { ap++; break; }
                        if (*ap != ',') goto err_parse;
                        ap = js_skip_ws(ap + 1, end);
                    }
                } else if (ap < end && *ap == '}') {
                    ap++;
                } else {
                    goto err_parse;
                }

                ap = js_skip_ws(ap, end);
                if (ap >= end) goto err_parse;
                if (*ap == ']') { break; }
                if (*ap != ',') goto err_parse;
                ap++;
            }
        }
    }
    buf_free(&kbuf); buf_free(&vbuf);

    for (size_t i = 0; i < n_jobs; i++) {
        if (jobs[i].window <= 0) jobs[i].window = def_window;
    }

    run_parallel(n_jobs, max_threads, act_tail_work_fn, jobs);

    Buf out;
    buf_init(&out);
    buf_reserve(&out, n_jobs * 1024 + 64);
    buf_push(&out, '[');
    for (size_t i = 0; i < n_jobs; i++) {
        ActivityTailJob *j = &jobs[i];
        if (i > 0) buf_push(&out, ',');
        buf_append_cstr(&out, "{\"id\":");
        buf_append_json_cstr(&out, j->id ? j->id : "");
        if (j->fallback) {
            buf_append_cstr(&out, ",\"fallback\":true,\"error\":false,\"partial\":false,\"hadParseError\":false,\"events\":[]}");
            continue;
        }
        if (j->io_error) {
            buf_append_cstr(&out, ",\"fallback\":false,\"error\":true,\"partial\":false,\"hadParseError\":true,\"events\":[]}");
            continue;
        }
        buf_append_cstr(&out, ",\"fallback\":false,\"error\":false,\"partial\":");
        buf_append_cstr(&out, j->partial ? "true" : "false");
        buf_append_cstr(&out, ",\"hadParseError\":");
        buf_append_cstr(&out, j->had_parse_error ? "true" : "false");
        buf_append_cstr(&out, ",\"events\":[");
        if (j->ev_buf.len > 0) buf_append(&out, j->ev_buf.data, j->ev_buf.len);
        buf_append_cstr(&out, "]}");
    }
    buf_push(&out, ']');

    for (size_t i = 0; i < n_jobs; i++) act_tail_job_free(&jobs[i]);
    free(jobs);

    if (out.oom) {
        buf_free(&out);
        return -1;
    }
    *out_json = out.data;
    return 0;

err_parse:
    buf_free(&kbuf); buf_free(&vbuf);
    for (size_t i = 0; i < n_jobs; i++) act_tail_job_free(&jobs[i]);
    free(jobs);
    return -1;
}
