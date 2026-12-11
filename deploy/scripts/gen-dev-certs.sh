#!/usr/bin/env bash
set -euo pipefail

# Generate a local Private Root CA and leaf TLS certificate (with SANs for localhost / IP)
# Usage: ./gen-dev-certs.sh [output_dir] [extra_san]

OUT_DIR="${1:-./deploy/certs}"
EXTRA_SAN="${2:-DNS:browser.example.com,DNS:localhost,IP:127.0.0.1}"
export MSYS_NO_PATHCONV=1
mkdir -p "$OUT_DIR"

openssl genrsa -out "$OUT_DIR/ca.key" 2048
openssl req -x509 -new -nodes -key "$OUT_DIR/ca.key" -sha256 -days 365 \
  -subj "/CN=RBP Internal Root CA" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -addext "subjectKeyIdentifier=hash" \
  -out "$OUT_DIR/ca.crt"

cat > "$OUT_DIR/server.ext" <<EOF
authorityKeyIdentifier=keyid,issuer
basicConstraints=CA:FALSE
keyUsage = digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = ${EXTRA_SAN}
EOF

openssl genrsa -out "$OUT_DIR/server.key" 2048
openssl req -new -key "$OUT_DIR/server.key" -subj "/CN=rbp-gateway" -out "$OUT_DIR/server.csr"
openssl x509 -req -in "$OUT_DIR/server.csr" -CA "$OUT_DIR/ca.crt" -CAkey "$OUT_DIR/ca.key" \
  -CAcreateserial -out "$OUT_DIR/server.crt" -days 365 -sha256 -extfile "$OUT_DIR/server.ext"

rm -f "$OUT_DIR/server.csr" "$OUT_DIR/server.ext"
echo "Generated CA ($OUT_DIR/ca.crt) and server cert ($OUT_DIR/server.crt)"
