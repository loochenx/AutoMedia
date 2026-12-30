package pan115

import (
	"bytes"
	"encoding/json"
	"io"

	"automedia/internal/adapter/storage"
)

// Decode the single protected snapshot without losing large numeric IDs or
// accepting duplicate object keys. The ordinary adapter decoder is unchanged
// for unprotected requests. A malformed snapshot is a known non-submission.
func decodeSelectedSnapshot(raw []byte) (map[string]any, error) {
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	value, err := selectedJSONValue(d, 0)
	root, ok := value.(map[string]any)
	if err != nil || !ok {
		return nil, storage.ErrShareSelectionUnproven
	}
	if _, err = d.Token(); err != io.EOF {
		return nil, storage.ErrShareSelectionUnproven
	}
	return root, nil
}

func selectedJSONValue(d *json.Decoder, depth int) (any, error) {
	if depth > 64 {
		return nil, storage.ErrShareSelectionUnproven
	}
	tok, err := d.Token()
	if err != nil {
		return nil, err
	}
	switch tok {
	case json.Delim('{'):
		out := map[string]any{}
		for d.More() {
			k, err := d.Token()
			if err != nil {
				return nil, err
			}
			key, ok := k.(string)
			if !ok {
				return nil, storage.ErrShareSelectionUnproven
			}
			if _, exists := out[key]; exists {
				return nil, storage.ErrShareSelectionUnproven
			}
			value, err := selectedJSONValue(d, depth+1)
			if err != nil {
				return nil, err
			}
			out[key] = value
		}
		close, err := d.Token()
		if err != nil || close != json.Delim('}') {
			return nil, storage.ErrShareSelectionUnproven
		}
		return out, nil
	case json.Delim('['):
		var out []any
		for d.More() {
			v, err := selectedJSONValue(d, depth+1)
			if err != nil {
				return nil, err
			}
			out = append(out, v)
		}
		close, err := d.Token()
		if err != nil || close != json.Delim(']') {
			return nil, storage.ErrShareSelectionUnproven
		}
		return out, nil
	case json.Delim('}'), json.Delim(']'):
		return nil, storage.ErrShareSelectionUnproven
	default:
		return tok, nil
	}
}
