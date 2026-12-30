package migration

import (
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"strings"

	"automedia/internal/proxy"
	"automedia/internal/storage/pathmap"
)

type MediaPaths struct {
	Mount, Local, Cloud, Key string
}

func (m MediaPaths) verify(assets []v6PresentAsset) error {
	if !path.IsAbs(m.Local) || !path.IsAbs(m.Cloud) || m.Mount == "" {
		return pathmap.ErrInvalidRoot
	}
	root, err := os.OpenRoot(m.Mount)
	if err != nil {
		return err
	}
	defer root.Close()
	key, err := proxy.LoadSigningKey(m.Key)
	if err != nil {
		return err
	}
	resolver, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: m.Cloud, LocalSTRMRoot: m.Local, CloudTempRoot: "/MediaTemp"})
	if err != nil {
		return err
	}
	seen := map[string]bool{}
	for i := range assets {
		a := &assets[i]
		rel := strings.TrimPrefix(a.Path, path.Clean(m.Local)+"/")
		if rel != path.Clean(rel) || !filepath.IsLocal(rel) || strings.Contains(rel, "\\") || path.Ext(rel) != ".strm" || seen[rel] {
			return errors.New("历史 STRM 路径重复或无效")
		}
		seen[rel] = true
		info, err := root.Lstat(rel)
		if err != nil || !info.Mode().IsRegular() || info.Size() > 8192 {
			return fmt.Errorf("资产 %s 缺少可核实的 STRM", a.ID)
		}
		f, err := root.Open(rel)
		if err != nil {
			return err
		}
		data, err := io.ReadAll(io.LimitReader(f, 8193))
		f.Close()
		if err != nil || len(data) > 8192 {
			return errors.New("读取 STRM 失败")
		}
		remote, pc, drive, sig, ok := proxy.ParseRedirectURL(string(data))
		if !ok || !proxy.VerifyRedirectSignature(remote, pc, drive, sig, key) {
			return fmt.Errorf("资产 %s 播放签名无效", a.ID)
		}
		local := path.Join(m.Local, rel)
		if _, err := resolver.LocalBinding(remote, local, a.TMDBID); err != nil {
			return fmt.Errorf("资产 %s 的云端路径与本地目录不一致", a.ID)
		}
		a.Path, a.Remote = local, remote
	}
	return nil
}
