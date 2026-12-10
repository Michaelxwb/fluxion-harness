/*
 * MUAD 命令审核 so 后端——**参考实现**（仅用于打通 ctypes 链路与部署验证）。
 *
 * 这不是生产审核策略：它只做一组保守的危险片段匹配，命中即 block，否则 allow。
 * 生产请把它替换为真实的审核逻辑，但保持下面的 C ABI 不变：
 *
 *   const char *muad_adjudicate(const char *req_json);
 *   void        muad_free(const char *p);
 *
 * 入参 req_json（由 Python 侧序列化，UTF-8）：
 *   {"command_id":"...","command_text":"...","tool_name":"...","source":"...","effect":"..."}
 *
 * 返回（malloc 的 NUL 结尾 UTF-8 串，由调用方 muad_free 释放）：
 *   {"decision":"allow|block|review|unavailable","reason":"..."}
 *
 * 决策集只有四种：allow / block / review / unavailable。返回非法值会被 Python 侧
 * 统一收敛成 unavailable，交由 on_unavailable 策略处理。
 *
 * 编译（Linux x86_64，glibc）：
 *   cc -O2 -fPIC -Wall -Wextra -shared -o libmuad_adjudicate.so muad_adjudicate.c
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* 保守危险片段：命中即 block。生产替换此处规则。 */
static const char *const DANGEROUS[] = {
    "rm -rf /",      /* 递归强删根下路径 */
    "rm -rf /*",
    "mkfs",          /* 格式化 */
    "dd if=",        /* 裸写设备 */
    "> /dev/sd",     /* 覆盖磁盘 */
    "chmod -R 777 /",/* 全盘放开权限 */
    ":(){",          /* fork 炸弹前缀 */
    "shutdown",
    "reboot",
    "init 0",
    "halt",
};

/* 从 JSON 顶层对象里取出一个字符串字段（够用即可；不追求完整 JSON 解析）。
 * 成功返回 1 并写入 out；找不到返回 0。 */
static int extract_json_string(const char *json, const char *key, char *out, size_t outsz)
{
    char pattern[128];
    const char *p;
    size_t o = 0;

    if (json == NULL || key == NULL || out == NULL || outsz == 0) {
        return 0;
    }
    snprintf(pattern, sizeof(pattern), "\"%s\"", key);
    p = strstr(json, pattern);
    if (p == NULL) {
        return 0;
    }
    p += strlen(pattern);
    while (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r') {
        p++;
    }
    if (*p != ':') {
        return 0;
    }
    p++;
    while (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r') {
        p++;
    }
    if (*p != '"') {
        return 0;
    }
    p++;

    while (*p != '\0' && *p != '"' && o + 1 < outsz) {
        if (*p == '\\' && p[1] != '\0') {
            p++;
            switch (*p) {
            case 'n': out[o++] = '\n'; break;
            case 't': out[o++] = '\t'; break;
            case 'r': out[o++] = '\r'; break;
            case '"': out[o++] = '"';  break;
            case '\\': out[o++] = '\\'; break;
            case '/': out[o++] = '/';  break;
            case 'u':
                /* \uXXXX：参考实现不还原码点，占位一个 '?' 以继续扫描。 */
                if (p[1] && p[2] && p[3] && p[4]) {
                    out[o++] = '?';
                    p += 4;
                }
                break;
            default: out[o++] = *p; break;
            }
            p++;
        } else {
            out[o++] = *p++;
        }
    }
    out[o] = '\0';
    return 1;
}

/* 复制字面量到 malloc 串（ctypes 侧通过 muad_free 释放）。 */
static const char *dup_literal(const char *s)
{
    size_t n = strlen(s) + 1;
    char *p = (char *)malloc(n);
    if (p != NULL) {
        memcpy(p, s, n);
    }
    return p;
}

const char *muad_adjudicate(const char *req_json)
{
    char command[8192];
    size_t i;

    command[0] = '\0';
    (void)extract_json_string(req_json, "command_text", command, sizeof(command));

    for (i = 0; i < sizeof(DANGEROUS) / sizeof(DANGEROUS[0]); i++) {
        if (DANGEROUS[i][0] != '\0' && strstr(command, DANGEROUS[i]) != NULL) {
            return dup_literal(
                "{\"decision\":\"block\",\"reason\":\"命中破坏性操作（参考规则）\"}");
        }
    }
    return dup_literal("{\"decision\":\"allow\",\"reason\":\"\"}");
}

void muad_free(const char *p)
{
    free((void *)p);
}
