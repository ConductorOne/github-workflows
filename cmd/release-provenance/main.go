// release-provenance emits SLSA v1 predicates from the trusted signing invocation.
// Cosign binds each predicate to its subject only after computing that subject's digest.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"regexp"
)

const buildType = "https://github.com/ConductorOne/github-workflows/blob/main/docs/release-workflow.md#build-type-v2"

var inputTypes = map[string]string{
	"tag": "string", "release_storage_name": "string", "go_main_package": "string",
	"brew_tap": "string", "go_source_hygiene": "boolean", "go_vulnerability_scan": "boolean",
	"verify_module_version": "boolean", "lambda": "boolean", "docker": "boolean",
	"dockerfile_template": "string", "docker_extra_files": "string", "msi": "boolean",
	"msi_wxs_path": "string", "windows_pre_build_script": "string", "brew": "boolean", "macos": "boolean",
}

func predicate(inputsJSON, producer, repository, ref, sourceCommit, workflowCommit, runID, attempt string) (map[string]any, error) {
	var inputs map[string]any
	if err := json.Unmarshal([]byte(inputsJSON), &inputs); err != nil {
		return nil, fmt.Errorf("parse invocation inputs: %w", err)
	}
	if len(inputs) != len(inputTypes) {
		return nil, fmt.Errorf("expected all sixteen invocation inputs")
	}
	for name, kind := range inputTypes {
		value, ok := inputs[name]
		if !ok || (kind == "string" && !isString(value)) || (kind == "boolean" && !isBool(value)) {
			return nil, fmt.Errorf("invalid invocation input %s", name)
		}
	}
	sha := regexp.MustCompile(`^[0-9a-f]{40}$`)
	decimal := regexp.MustCompile(`^[1-9][0-9]*$`)
	if !sha.MatchString(sourceCommit) || !sha.MatchString(workflowCommit) || !decimal.MatchString(runID) || !decimal.MatchString(attempt) || repository == "" || ref == "" {
		return nil, fmt.Errorf("invalid trusted invocation identity")
	}
	jobs := map[string]map[string]any{
		"binaries": {"id": "goreleaser-binaries", "runner": "macos-latest-xlarge", "identityToken": false},
		"windows":  {"id": "goreleaser-windows", "runner": "windows-latest", "identityToken": false},
		"docker":   {"id": "goreleaser-docker", "runner": "ubuntu-latest", "identityToken": false},
	}
	if inputs["macos"] == false {
		jobs["binaries"]["runner"] = "ubuntu-latest"
	}
	var producers []map[string]any
	if producer == "checksums" {
		producers = append(producers, jobs["binaries"])
		if inputs["msi"] == true {
			producers = append(producers, jobs["windows"])
		}
	} else if job, ok := jobs[producer]; ok {
		producers = append(producers, job)
	} else {
		return nil, fmt.Errorf("unknown producer %q", producer)
	}
	inputs["repository"] = repository
	inputs["ref"] = ref
	return map[string]any{
		"buildDefinition": map[string]any{
			"buildType":          buildType,
			"externalParameters": inputs,
			"internalParameters": map[string]any{"buildJobs": producers},
			"resolvedDependencies": []any{
				map[string]any{"uri": "git+https://github.com/" + repository + "@" + ref, "digest": map[string]string{"gitCommit": sourceCommit}},
				map[string]any{"uri": "git+https://github.com/ConductorOne/github-workflows@" + workflowCommit, "digest": map[string]string{"gitCommit": workflowCommit}},
			},
		},
		"runDetails": map[string]any{
			"builder":  map[string]string{"id": "https://github.com/ConductorOne/github-workflows/.github/workflows/release.yaml@" + workflowCommit},
			"metadata": map[string]string{"invocationId": "https://github.com/" + repository + "/actions/runs/" + runID + "/attempts/" + attempt},
		},
	}, nil
}

func isString(value any) bool { _, ok := value.(string); return ok }
func isBool(value any) bool   { _, ok := value.(bool); return ok }

func main() {
	producer := flag.String("producer", "", "binaries, windows, docker, or checksums")
	flag.Parse()
	value, err := predicate(os.Getenv("RELEASE_INPUTS"), *producer, os.Getenv("GITHUB_REPOSITORY"), os.Getenv("GITHUB_REF"), os.Getenv("VERIFIED_COMMIT"), os.Getenv("WORKFLOW_COMMIT"), os.Getenv("GITHUB_RUN_ID"), os.Getenv("GITHUB_RUN_ATTEMPT"))
	if err == nil {
		encoder := json.NewEncoder(os.Stdout)
		encoder.SetIndent("", "  ")
		err = encoder.Encode(value)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "release-provenance:", err)
		os.Exit(1)
	}
}
