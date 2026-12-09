#!/bin/zsh
cd -- "${0:A:h}" || exit 1
/usr/bin/env python3 ./analyze.py "$@"
result=$?
if [[ -t 0 && $# -eq 0 ]]; then
  printf '\n按回车关闭此窗口。'
  read -r
fi
exit "$result"
