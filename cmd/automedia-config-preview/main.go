// Command automedia-config-preview is an offline plan printer: it reads one
// normalized synthetic projection from stdin. No file discovery, DB/HTTP
// client, credentials, apply switch, or production service dependencies.
package main

import (
	"automedia/internal/configmigration"
	"encoding/json"
	"fmt"
	"io"
	"os"
)

func run(args []string, in io.Reader, out io.Writer) error {
	if len(args) != 0 {
		return configmigration.ErrInput
	}
	s, t, err := configmigration.ReadEnvelope(in)
	if err != nil {
		return err
	}
	p, err := configmigration.Preview(s, t)
	if err != nil {
		return err
	}
	return json.NewEncoder(out).Encode(p)
}
func main() {
	if err := run(os.Args[1:], os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "配置预览失败：输入或证据不完整。未执行任何更改。")
		os.Exit(1)
	}
}
