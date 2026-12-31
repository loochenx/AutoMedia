package settings

import (
	"bytes"
	"encoding/json"
	"io"
)

// ParseObject requires exactly one object and rejects duplicate keys (also nested).
// Errors never quote an untrusted field name, raw JSON, or credential.
func ParseObject(b []byte) (map[string]json.RawMessage, error) {
	if len(b) > 2<<20 {
		return nil, ErrInvalid
	}
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.UseNumber()
	t, e := dec.Token()
	if e != nil || t != json.Delim('{') {
		return nil, ErrInvalid
	}
	if e = scanObject(dec, 0); e != nil {
		return nil, e
	}
	if _, e = dec.Token(); e != io.EOF {
		return nil, ErrInvalid
	}
	var m map[string]json.RawMessage
	if json.Unmarshal(b, &m) != nil {
		return nil, ErrInvalid
	}
	return m, nil
}
func scanObject(d *json.Decoder, depth int) error {
	keys := map[string]bool{}
	for d.More() {
		k, e := d.Token()
		s, ok := k.(string)
		if e != nil || !ok || keys[s] {
			return ErrInvalid
		}
		keys[s] = true
		if e = scanValue(d, depth+1); e != nil {
			return e
		}
	}
	t, e := d.Token()
	if e != nil || t != json.Delim('}') {
		return ErrInvalid
	}
	return nil
}
func scanValue(d *json.Decoder, depth int) error {
	if depth > 32 {
		return ErrInvalid
	}
	t, e := d.Token()
	if e != nil {
		return ErrInvalid
	}
	switch t {
	case json.Delim('{'):
		return scanObject(d, depth)
	case json.Delim('['):
		for d.More() {
			if e = scanValue(d, depth+1); e != nil {
				return e
			}
		}
		end, err := d.Token()
		if err != nil || end != json.Delim(']') {
			return ErrInvalid
		}
	}
	return nil
}
