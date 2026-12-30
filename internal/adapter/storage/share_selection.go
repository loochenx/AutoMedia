package storage

import "errors"

// The share has not been received; a safe explicit file subset was not proven.
var ErrShareSelectionUnproven = errors.New("历史分集转存结果未核实，无法确认候选分享的安全文件范围")
