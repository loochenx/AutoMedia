package pan115

import (
	"errors"
	"testing"
)

func TestOnlyShareDeathIsPermanent(t *testing.T) {
	for _, tc := range []struct {
		msg     string
		expired bool
	}{{"登录已过期", false}, {"操作已取消", false}, {"提取码已失效", false}, {"分享文件已过期", true}, {"分享者取消了分享", true}} {
		if b := errors.Is(classifyShareErr(map[string]any{"message": tc.msg}), ErrShareExpired); b != tc.expired {
			t.Errorf("%s: %t", tc.msg, b)
		}
	}
}
