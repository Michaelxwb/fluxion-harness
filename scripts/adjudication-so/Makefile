# 构建 MUAD 命令审核 so 后端（参考实现）。
# 产物：libmuad_adjudicate.so（Linux x86_64 / glibc）。
#
# 用法：
#   make                 # 默认 cc
#   make CC=gcc          # 指定编译器
#   make clean

CC ?= cc
CFLAGS ?= -O2 -fPIC -Wall -Wextra
TARGET := libmuad_adjudicate.so
SRC := muad_adjudicate.c

$(TARGET): $(SRC)
	$(CC) $(CFLAGS) -shared -o $@ $<

clean:
	rm -f $(TARGET)

.PHONY: clean
