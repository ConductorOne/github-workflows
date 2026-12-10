package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestBuildAssetRequiresSignatureBundle(t *testing.T) {
	for _, filename := range []string{"example.zip", "example.msi"} {
		t.Run(filename, func(t *testing.T) {
			dir := t.TempDir()
			assetPath := filepath.Join(dir, filename)
			if err := os.WriteFile(assetPath, []byte("asset"), 0600); err != nil {
				t.Fatal(err)
			}
			baseURL := "https://dist.example/releases/v1"
			if _, err := buildAsset(assetPath, filename, "application/octet-stream", baseURL, dir); err == nil || !strings.Contains(err.Error(), "signature bundle") {
				t.Fatalf("missing bundle error = %v", err)
			}
			bundlePath := assetPath + ".sigstore.json"
			if err := os.Mkdir(bundlePath, 0700); err != nil {
				t.Fatal(err)
			}
			if _, err := buildAsset(assetPath, filename, "application/octet-stream", baseURL, dir); err == nil {
				t.Fatal("directory accepted as signature bundle")
			}
			if err := os.Remove(bundlePath); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(bundlePath, []byte("bundle"), 0600); err != nil {
				t.Fatal(err)
			}
			asset, err := buildAsset(assetPath, filename, "application/octet-stream", baseURL, dir)
			if err != nil {
				t.Fatal(err)
			}
			if got := asset.GetSignatureHref(); got != baseURL+"/"+filename+".sigstore.json" {
				t.Fatalf("signature href = %q", got)
			}
			if asset.GetCertificateHref() != "" {
				t.Fatal("bundle asset has a detached certificate reference")
			}
		})
	}
}
