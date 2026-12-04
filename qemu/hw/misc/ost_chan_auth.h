/*
 * Front-end channel authentication (NOTES 10af.4), shared by bstvmsg's controls channel and
 * bstcamera's channel. Both are localhost TCP sockets any local process (another user's, or
 * a web page posting to 127.0.0.1) could open. The front-end writes a per-launch random token
 * to a file only its user can read (the `tokenfile` device property names it; the token
 * itself never appears in argv) and sends `auth <token>` as the first line of every
 * connection. Until then the device reads nothing else and sends nothing; a wrong first line,
 * an overlong one or no line within OST_AUTH_TIMEOUT_MS drops the connection (the socket
 * serves one client at a time, so a silent client must not hold it).
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef OST_CHAN_AUTH_H
#define OST_CHAN_AUTH_H

#include "qapi/error.h"

#define OST_AUTH_TIMEOUT_MS 3000
#define OST_TOKEN_MIN       32
#define OST_TOKEN_MAX       64          /* "auth " + 64 fits bstcamera's 128-byte line */

/* Read the token file: lowercase hex, OST_TOKEN_MIN..MAX characters, surrounding whitespace
 * ignored. NULL with errp set on any problem (a device given a tokenfile never runs open). */
static inline char *ost_auth_load(const char *path, const char *dev, Error **errp)
{
    g_autofree char *txt = NULL;
    g_autoptr(GError) gerr = NULL;
    size_t n;

    if (!g_file_get_contents(path, &txt, NULL, &gerr)) {
        error_setg(errp, "%s: tokenfile: %s", dev, gerr->message);
        return NULL;
    }
    g_strstrip(txt);
    n = strlen(txt);
    if (n < OST_TOKEN_MIN || n > OST_TOKEN_MAX) {
        error_setg(errp, "%s: tokenfile: token must be %d..%d hex characters", dev,
                   OST_TOKEN_MIN, OST_TOKEN_MAX);
        return NULL;
    }
    for (size_t i = 0; i < n; i++) {
        if (!g_ascii_isxdigit(txt[i]) || g_ascii_isupper(txt[i])) {
            error_setg(errp, "%s: tokenfile: token must be lowercase hex", dev);
            return NULL;
        }
    }
    return g_steal_pointer(&txt);
}

/* A byte allowed in the first (auth) line: no control characters, so a NUL cannot cut the
 * line short of what the peer sent ("auth <token>\0junk" must not pass as the token). */
static inline bool ost_auth_byte_ok(unsigned char c)
{
    return c >= 0x20 && c != 0x7f;
}

/* `line` (without its newline) is exactly "auth <token>". Constant time in the token. */
static inline bool ost_auth_check(const char *token, const char *line)
{
    size_t n = strlen(token), m;
    unsigned diff = 0;

    if (strncmp(line, "auth ", 5) != 0) {
        return false;
    }
    line += 5;
    m = strlen(line);
    for (size_t i = 0; i < n; i++) {
        diff |= (unsigned char)token[i] ^ (unsigned char)(i < m ? line[i] : 0);
    }
    return diff == 0 && m == n;
}

#endif
