package jose

import (
	"crypto/rand"
	"crypto/rsa"
	"encoding/base64"
	"github.com/go-jose/go-jose/v3/json"
	"math/big"
	"strings"
	"testing"
)

func TestRsaKeyChecks(t *testing.T) {
	rsaTestKey, err := rsa.GenerateKey(rand.Reader, 1024)
	if err != nil {
		t.Fatal(err)
	}
	defer func(old int) { MaxRSAModulusBits = old }(MaxRSAModulusBits)

	// oddOfBits returns an odd integer of exactly the given bit length.
	oddOfBits := func(bits int) *byteBuffer {
		n := new(big.Int).Lsh(big.NewInt(1), uint(bits-1))
		return newBuffer(n.SetBit(n, 0, 1).Bytes())
	}

	testCases := []struct {
		name    string
		public  bool                 // parse as a public key (n and e only)
		limit   int                  // override for MaxRSAModulusBits, 0 for default
		mutate  func(*rawJSONWebKey) // applied to a valid JWK of rsaTestKey
		wantErr string               // substring of the expected error, empty for success
	}{
		{
			name:   "public key, modulus one under limit",
			public: true,
			mutate: func(jwk *rawJSONWebKey) { jwk.N = oddOfBits(MaxRSAModulusBits - 1) },
		},
		{
			name:   "public key, modulus at limit",
			public: true,
			mutate: func(jwk *rawJSONWebKey) { jwk.N = oddOfBits(MaxRSAModulusBits) },
		},
		{
			name:    "public key, modulus over limit",
			public:  true,
			mutate:  func(jwk *rawJSONWebKey) { jwk.N = oddOfBits(MaxRSAModulusBits + 1) },
			wantErr: "modulus too large",
		},
		{
			name:    "private key, modulus over limit",
			mutate:  func(jwk *rawJSONWebKey) { jwk.N = oddOfBits(MaxRSAModulusBits + 1) },
			wantErr: "modulus too large",
		},
		{
			name:    "public key, limit lowered below key",
			public:  true,
			limit:   rsaTestKey.N.BitLen() - 1,
			wantErr: "modulus too large",
		},
		{
			name:    "private key, limit lowered below key",
			limit:   rsaTestKey.N.BitLen() - 1,
			wantErr: "modulus too large",
		},
		{
			name:   "public key, limit raised to key",
			public: true,
			limit:  rsaTestKey.N.BitLen(),
		},
		{
			name:  "private key, limit raised to key",
			limit: rsaTestKey.N.BitLen(),
		},
		{
			name: "p nudged",
			mutate: func(jwk *rawJSONWebKey) {
				jwk.P = newBuffer(new(big.Int).Add(rsaTestKey.Primes[0], big.NewInt(2)).Bytes())
			},
			wantErr: "p * q != n",
		},
		{
			name:    "p = q",
			mutate:  func(jwk *rawJSONWebKey) { jwk.Q = jwk.P },
			wantErr: "p * q != n",
		},
		{
			name:    "p = 1",
			mutate:  func(jwk *rawJSONWebKey) { jwk.P = newBufferFromInt(1) },
			wantErr: "p * q != n",
		},
		{
			name:    "p = 0",
			mutate:  func(jwk *rawJSONWebKey) { jwk.P = newBuffer([]byte{}) },
			wantErr: "p * q != n",
		},
		{
			name:    "enormous p",
			mutate:  func(jwk *rawJSONWebKey) { jwk.P = oddOfBits(1 << 20) },
			wantErr: "p * q != n",
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			MaxRSAModulusBits = 4096
			jwk, err := fromRsaPrivateKey(rsaTestKey)
			if err != nil {
				t.Fatal(err)
			}
			if tc.mutate != nil {
				tc.mutate(jwk)
			}
			if tc.limit != 0 {
				MaxRSAModulusBits = tc.limit
			}

			if tc.public {
				_, err = rawJSONWebKey{N: jwk.N, E: jwk.E}.rsaPublicKey()
			} else {
				_, err = jwk.rsaPrivateKey()
			}

			if tc.wantErr == "" {
				if err != nil {
					t.Fatal(err)
				}
			} else if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Errorf("expected error containing %q, got %v", tc.wantErr, err)
			}
		})
	}
}

// Private parameters must be rejected before any expensive key validation.
func TestHeaderPrivateParametersRejected(t *testing.T) {
	for _, field := range []string{"k", "d", "p", "q", "dp", "dq", "qi"} {
		t.Run(field, func(t *testing.T) {
			material := json.RawMessage(`{"kty":"RSA","n":"AQAB","e":"AQAB","` + field + `":"AQAB"}`)
			if _, err := (rawHeader{headerJWK: &material}).sanitized(); err == nil || !strings.Contains(err.Error(), "JWK contains private parameters") {
				t.Fatalf("JWK header accepted private field %s: %v", field, err)
			}
			if _, err := (rawHeader{headerEPK: &material}).getEPK(); err == nil || !strings.Contains(err.Error(), "JWK contains private parameters") {
				t.Fatalf("EPK header accepted private field %s: %v", field, err)
			}
		})
	}
}

func TestAllJWSFormatsRejectPrivateEmbeddedKey(t *testing.T) {
	header := `{"alg":"RS256","jwk":{"kty":"RSA","n":"AQAB","e":"AQAB","d":"AQAB"}}`
	protected := base64.RawURLEncoding.EncodeToString([]byte(header))
	messages := map[string]string{
		"compact":               protected + ".dGVzdA.dGVzdA",
		"flattened_protected":   `{"protected":"` + protected + `","payload":"dGVzdA","signature":"dGVzdA"}`,
		"flattened_unprotected": `{"header":` + header + `,"payload":"dGVzdA","signature":"dGVzdA"}`,
		"general_protected":     `{"payload":"dGVzdA","signatures":[{"protected":"` + protected + `","signature":"dGVzdA"}]}`,
		"general_unprotected":   `{"payload":"dGVzdA","signatures":[{"header":` + header + `,"signature":"dGVzdA"}]}`,
	}
	for name, message := range messages {
		t.Run(name, func(t *testing.T) {
			if _, err := ParseSigned(message); err == nil || !strings.Contains(err.Error(), "JWK contains private parameters") {
				t.Fatalf("expected early rejection, got %v", err)
			}
		})
	}
}

func TestJWERejectsPrivateEmbeddedKey(t *testing.T) {
	header := `{"alg":"RSA-OAEP","enc":"A128GCM","jwk":{"kty":"RSA","n":"AQAB","e":"AQAB","d":"AQAB"}}`
	protected := base64.RawURLEncoding.EncodeToString([]byte(header))
	messages := map[string]string{
		"compact":   protected + ".dGVzdA.dGVzdA.dGVzdA.dGVzdA",
		"flattened": `{"protected":"` + protected + `","encrypted_key":"dGVzdA","iv":"dGVzdA","ciphertext":"dGVzdA","tag":"dGVzdA"}`,
		"general":   `{"protected":"` + protected + `","recipients":[{"encrypted_key":"dGVzdA"}],"iv":"dGVzdA","ciphertext":"dGVzdA","tag":"dGVzdA"}`,
	}
	for name, message := range messages {
		t.Run(name, func(t *testing.T) {
			if _, err := ParseEncrypted(message); err == nil || !strings.Contains(err.Error(), "JWK contains private parameters") {
				t.Fatalf("expected early rejection, got %v", err)
			}
		})
	}
}

// Trusted, direct JWK parsing still supports private keys.
func TestDirectPrivateJWKStillParses(t *testing.T) {
	key, err := rsa.GenerateKey(rand.Reader, 1024)
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(JSONWebKey{Key: key})
	if err != nil {
		t.Fatal(err)
	}
	var decoded JSONWebKey
	if err := decoded.UnmarshalJSON(encoded); err != nil {
		t.Fatal(err)
	}
	if _, ok := decoded.Key.(*rsa.PrivateKey); !ok {
		t.Fatalf("unexpected key type: %T", decoded.Key)
	}
}
