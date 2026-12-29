package pan115

import (
	"bytes"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"math/big"
)

const m115KeySize = 16

var m115XorKeySeed = []byte{
	0xF0, 0xE5, 0x69, 0xAE, 0xBF, 0xDC, 0xBF, 0x8A,
	0x1A, 0x45, 0xE8, 0xBE, 0x7D, 0xA6, 0x73, 0xB8,
	0xDE, 0x8F, 0xE7, 0xC4, 0x45, 0xDA, 0x86, 0xC4,
	0x9B, 0x64, 0x8B, 0x14, 0x6A, 0xB4, 0xF1, 0xAA,
	0x38, 0x01, 0x35, 0x9E, 0x26, 0x69, 0x2C, 0x86,
	0x00, 0x6B, 0x4F, 0xA5, 0x36, 0x34, 0x62, 0xA6,
	0x2A, 0x96, 0x68, 0x18, 0xF2, 0x4A, 0xFD, 0xBD,
	0x6B, 0x97, 0x8F, 0x4D, 0x8F, 0x89, 0x13, 0xB7,
	0x6C, 0x8E, 0x93, 0xED, 0x0E, 0x0D, 0x48, 0x3E,
	0xD7, 0x2F, 0x88, 0xD8, 0xFE, 0xFE, 0x7E, 0x86,
	0x50, 0x95, 0x4F, 0xD1, 0xEB, 0x83, 0x26, 0x34,
	0xDB, 0x66, 0x7B, 0x9C, 0x7E, 0x9D, 0x7A, 0x81,
	0x32, 0xEA, 0xB6, 0x33, 0xDE, 0x3A, 0xA9, 0x59,
	0x34, 0x66, 0x3B, 0xAA, 0xBA, 0x81, 0x60, 0x48,
	0xB9, 0xD5, 0x81, 0x9C, 0xF8, 0x6C, 0x84, 0x77,
	0xFF, 0x54, 0x78, 0x26, 0x5F, 0xBE, 0xE8, 0x1E,
	0x36, 0x9F, 0x34, 0x80, 0x5C, 0x45, 0x2C, 0x9B,
	0x76, 0xD5, 0x1B, 0x8F, 0xCC, 0xC3, 0xB8, 0xF5,
}

var m115XorClientKey = []byte{
	0x78, 0x06, 0xAD, 0x4C, 0x33, 0x86, 0x5D, 0x18,
	0x4C, 0x01, 0x3F, 0x46,
}

var (
	m115RSAN, _ = new(big.Int).SetString(
		"8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b86021"+
			"36477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad633"+
			"8c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f1"+
			"0a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683",
		16,
	)
	m115RSAE   = big.NewInt(0x10001)
	m115KeyLen = m115RSAN.BitLen() / 8
)

// GenerateM115Key returns a fresh 16-byte one-time session key for 115 direct-link calls.
func GenerateM115Key() ([]byte, error) {
	key := make([]byte, m115KeySize)
	if _, err := rand.Read(key); err != nil {
		return nil, err
	}
	return key, nil
}

func deriveM115XorKey(seed []byte, size int) []byte {
	key := make([]byte, size)
	for i := 0; i < size; i++ {
		key[i] = byte((int(seed[i]) + int(m115XorKeySeed[size*i])) & 0xFF)
		key[i] ^= m115XorKeySeed[size*(size-i-1)]
	}
	return key
}

func xorTransformInPlace(data, key []byte) {
	size := len(data)
	mod := size % 4
	for i := 0; i < mod; i++ {
		data[i] ^= key[i%len(key)]
	}
	for i := mod; i < size; i++ {
		data[i] ^= key[(i-mod)%len(key)]
	}
}

func reverseInPlace(b []byte) {
	for i, j := 0, len(b)-1; i < j; i, j = i+1, j-1 {
		b[i], b[j] = b[j], b[i]
	}
}

func rsaEncryptM115(data []byte) ([]byte, error) {
	chunkMax := m115KeyLen - 11
	out := make([]byte, 0, ((len(data)/chunkMax)+1)*m115KeyLen)
	for start := 0; start < len(data); start += chunkMax {
		end := start + chunkMax
		if end > len(data) {
			end = len(data)
		}
		chunk := data[start:end]
		padSize := m115KeyLen - len(chunk) - 3
		pad := make([]byte, padSize)
		if _, err := rand.Read(pad); err != nil {
			return nil, err
		}
		for i := range pad {
			pad[i] = (pad[i] % 0xFF) + 0x01
		}
		block := make([]byte, 0, m115KeyLen)
		block = append(block, 0x00, 0x02)
		block = append(block, pad...)
		block = append(block, 0x00)
		block = append(block, chunk...)

		m := new(big.Int).SetBytes(block)
		c := new(big.Int).Exp(m, m115RSAE, m115RSAN)
		enc := make([]byte, m115KeyLen)
		c.FillBytes(enc)
		out = append(out, enc...)
	}
	return out, nil
}

func rsaDecryptM115(data []byte) ([]byte, error) {
	if len(data) == 0 || len(data)%m115KeyLen != 0 {
		return nil, errors.New("invalid 115 RSA payload length")
	}
	out := make([]byte, 0, len(data))
	for start := 0; start < len(data); start += m115KeyLen {
		chunk := data[start : start+m115KeyLen]
		c := new(big.Int).SetBytes(chunk)
		p := new(big.Int).Exp(c, m115RSAE, m115RSAN)
		raw := p.Bytes()
		if len(raw) < 2 {
			return nil, errors.New("invalid 115 RSA padding")
		}
		sep := bytes.IndexByte(raw[1:], 0x00)
		if sep < 0 {
			return nil, errors.New("115 RSA padding separator not found")
		}
		out = append(out, raw[sep+2:]...)
	}
	return out, nil
}

// EncodeM115 encodes a request body for 115's proapi direct-link endpoint.
func EncodeM115(payload, key []byte) (string, error) {
	if len(key) < m115KeySize {
		return "", errors.New("m115 session key must be 16 bytes")
	}
	body := append([]byte(nil), payload...)
	xorTransformInPlace(body, deriveM115XorKey(key, 4))
	reverseInPlace(body)
	xorTransformInPlace(body, m115XorClientKey)

	combined := make([]byte, 0, m115KeySize+len(body))
	combined = append(combined, key[:m115KeySize]...)
	combined = append(combined, body...)

	enc, err := rsaEncryptM115(combined)
	if err != nil {
		return "", err
	}
	return base64.StdEncoding.EncodeToString(enc), nil
}

// DecodeM115 decodes a 115 direct-link response encrypted for session key.
func DecodeM115(encoded string, key []byte) ([]byte, error) {
	if len(key) < m115KeySize {
		return nil, errors.New("m115 session key must be 16 bytes")
	}
	raw, err := base64.StdEncoding.DecodeString(encoded)
	if err != nil {
		return nil, err
	}
	plain, err := rsaDecryptM115(raw)
	if err != nil {
		return nil, err
	}
	if len(plain) < m115KeySize {
		return nil, errors.New("115 decoded payload too short")
	}
	body := append([]byte(nil), plain[m115KeySize:]...)
	xorTransformInPlace(body, deriveM115XorKey(plain[:m115KeySize], 12))
	reverseInPlace(body)
	xorTransformInPlace(body, deriveM115XorKey(key, 4))
	return body, nil
}
