package main

import (
	"encoding/json"
	"strings"
	"testing"
)

func invocationInputs(t *testing.T, msi bool) string {
	t.Helper()
	inputs := map[string]any{}
	for name, kind := range inputTypes {
		if kind == "boolean" {
			inputs[name] = false
		} else {
			inputs[name] = "value-" + name
		}
	}
	inputs["msi"] = msi
	inputs["tag"] = "v1.2.3"
	inputs["windows_pre_build_script"] = "scripts/pre-build.sh"
	data, err := json.Marshal(inputs)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func TestTrustedFieldOrigins(t *testing.T) {
	for _, producer := range []string{"binaries", "windows", "docker", "checksums"} {
		for _, msi := range []bool{false, true} {
			inputs := invocationInputs(t, msi)
			value, err := predicate(inputs, producer, "ConductorOne/example", "refs/tags/v1.2.3", strings.Repeat("a", 40), strings.Repeat("b", 40), "123", "2")
			if err != nil {
				t.Fatal(err)
			}
			definition := value["buildDefinition"].(map[string]any)
			if definition["buildType"] != buildType {
				t.Fatal("incorrect build type")
			}
			external := definition["externalParameters"].(map[string]any)
			var original map[string]any
			if err := json.Unmarshal([]byte(inputs), &original); err != nil {
				t.Fatal(err)
			}
			if len(external) != 18 || external["repository"] != "ConductorOne/example" || external["ref"] != "refs/tags/v1.2.3" {
				t.Fatal("missing invocation parameters")
			}
			for key, expected := range original {
				if external[key] != expected {
					t.Fatalf("input %s was not copied from trusted invocation", key)
				}
			}
			dependencies := definition["resolvedDependencies"].([]any)
			for index, commit := range []string{strings.Repeat("a", 40), strings.Repeat("b", 40)} {
				if dependencies[index].(map[string]any)["digest"].(map[string]string)["gitCommit"] != commit {
					t.Fatal("dependency not bound to verified commit")
				}
			}
			jobs := definition["internalParameters"].(map[string]any)["buildJobs"].([]map[string]any)
			expectedJobs := 1
			if producer == "checksums" && msi {
				expectedJobs = 2
			}
			if len(jobs) != expectedJobs {
				t.Fatal("incorrect combined producer set")
			}
			for _, job := range jobs {
				if job["identityToken"] != false || job["runner"] == "" || job["id"] == "" {
					t.Fatal("missing constant build authority")
				}
			}
			metadata := value["runDetails"].(map[string]any)["metadata"].(map[string]string)
			if len(metadata) != 1 || metadata["invocationId"] != "https://github.com/ConductorOne/example/actions/runs/123/attempts/2" {
				t.Fatal("invocation must name signing attempt, without untrusted timestamps")
			}
		}
	}
}

func TestBinaryRunnerFollowsMacosInput(t *testing.T) {
	for _, macos := range []bool{false, true} {
		input := invocationInputs(t, true)
		runner := "ubuntu-latest"
		if macos {
			input = strings.Replace(input, `"macos":false`, `"macos":true`, 1)
			runner = "macos-latest-xlarge"
		}
		for _, producer := range []string{"binaries", "checksums"} {
			value, err := predicate(input, producer, "repo", "ref", strings.Repeat("a", 40), strings.Repeat("b", 40), "123", "1")
			if err != nil {
				t.Fatal(err)
			}
			definition := value["buildDefinition"].(map[string]any)
			jobs := definition["internalParameters"].(map[string]any)["buildJobs"].([]map[string]any)
			if jobs[0]["runner"] != runner || jobs[0]["identityToken"] != false {
				t.Fatalf("macos=%v: wrong binary runner or authority: %v", macos, jobs[0])
			}
			if definition["externalParameters"].(map[string]any)["macos"] != macos {
				t.Fatal("macos input not attested")
			}
		}
	}
}

func TestRejectFalseOrIncompleteInvocation(t *testing.T) {
	for _, input := range []string{"{}", `{"tag":"v1.2.3","source_commit":"false"}`, strings.Replace(invocationInputs(t, true), `"msi":true`, `"msi":"true"`, 1), strings.Replace(invocationInputs(t, true), `"macos":false`, `"macos":"false"`, 1)} {
		if _, err := predicate(input, "binaries", "repo", "ref", strings.Repeat("a", 40), strings.Repeat("b", 40), "123", "1"); err == nil {
			t.Fatal("accepted false invocation shape")
		}
	}
	if _, err := predicate(invocationInputs(t, true), "binaries", "repo", "ref", "event-sha", strings.Repeat("b", 40), "123", "1"); err == nil {
		t.Fatal("accepted unverified source")
	}
}
