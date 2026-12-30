// Offline-only rehearsal. No production hostname, network operation, arbitrary
// output path or in-place restore option exists in this command.
package main

import (
	"automedia/internal/configmigration/offline"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"strings"
)

type keys []string

func (k *keys) Set(v string) error {
	if v == "" {
		return offline.ErrApproval
	}
	*k = append(*k, v)
	return nil
}
func (k *keys) String() string { return "" }
func run(ctx context.Context, args []string, out io.Writer) error {
	f := flag.NewFlagSet("automedia-rehearse-config", flag.ContinueOnError)
	f.SetOutput(io.Discard)
	var in offline.Inputs
	var approved string
	var revision int64
	var chosen keys
	f.StringVar(&in.Manifest, "manifest", "", "冻结备份清单")
	f.StringVar(&in.ManifestSHA256, "manifest-sha256", "", "独立核准的清单摘要")
	f.StringVar(&in.V7Instance, "target-instance", "", "独立核准的实例指纹")
	f.StringVar(&in.V6DB, "v6-db", "", "离线 v6 *.frozen.db")
	f.StringVar(&in.V7DB, "v7-db", "", "离线 v7 *.frozen.db")
	f.StringVar(&in.Config, "config", "", "旧 config.json")
	f.StringVar(&in.CredentialIndex, "credential-index", "", "credential-presence.json（仅布尔存在性）")
	f.StringVar(&approved, "approve-plan", "", "仅写新副本：批准预览摘要")
	f.Int64Var(&revision, "expected-revision", -1, "预览时的注册表版本")
	f.Var(&chosen, "select", "逐项指定已批准 key；可重复")
	if f.Parse(args) != nil || f.NArg() != 0 {
		return offline.ErrApproval
	}
	if approved == "" && (len(chosen) > 0 || revision != -1) || approved != "" && (len(chosen) == 0 || revision < 1) {
		return offline.ErrApproval
	}
	cp, e := offline.New(ctx, in)
	if e != nil {
		return e
	}
	closed := false
	defer func() {
		if !closed {
			_, _ = cp.Close(false)
		}
	}()
	if approved == "" {
		p, e := cp.Preview(ctx)
		if e != nil {
			return e
		}
		return json.NewEncoder(out).Encode(p)
	}
	rc, e := cp.Apply(ctx, strings.TrimSpace(approved), revision, in.V7Instance, chosen)
	if e != nil {
		return e
	}
	path, e := cp.Close(true)
	closed = true
	if e != nil {
		return e
	}
	return json.NewEncoder(out).Encode(struct {
		Receipt offline.Receipt `json:"receipt"`
		Copy    string          `json:"newOfflineCopy"`
	}{rc, path})
}
func main() {
	if e := run(context.Background(), os.Args[1:], os.Stdout); e != nil {
		fmt.Fprintln(os.Stderr, "离线恢复未输出副本。请核对冻结文件、预览、登记版本和选中项。原库未修改。")
		os.Exit(1)
	}
}
