# opa test acc/pkg/data/conforma  (proposal 066 step 8)
package main_test

import rego.v1

import data.main

_sha := "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

_prod := {
	"allow_empty_attestation_bundle": false,
	"require_signed_attestations": true,
	"required_attestations": [{"kind": "eval_pass", "predicate_type": "", "require_verdict_pass": true}],
}

_att(verified, verdicts) := {
	"kind": "eval_pass", "sha256": _sha, "predicate_type": "", "verified": verified,
	"signer_identity": "", "data": {"verdicts": verdicts},
}

_msgs(inp, rd) := {d.msg | some d in main.deny with input as inp with data.rule_data as rd}

test_signed_passing_evidence_is_accepted if {
	count(_msgs({"subject": {"sha256": _sha}, "attestations": [_att(true, {"m": "pass"})]}, _prod)) == 0
}

test_unsigned_evidence_is_refused if {
	"eval_pass: attestation is not signed (the policy requires signed in-toto attestations)" in _msgs(
		{"subject": {"sha256": _sha}, "attestations": [_att(false, {"m": "pass"})]}, _prod)
}

test_empty_bundle_refused_by_prod_accepted_by_dev if {
	_msgs({"attestations": []}, _prod) == {"attestation bundle is empty", "missing required attestation: eval_pass"}
	count(_msgs({"attestations": []}, object.union(_prod, {"allow_empty_attestation_bundle": true}))) == 0
}

test_failed_model_is_named if {
	"eval_pass: non-pass verdicts on models: ['b']" in _msgs(
		{"subject": {"sha256": _sha}, "attestations": [_att(true, {"a": "pass", "b": "fail"})]}, _prod)
}

test_evidence_for_another_package_is_refused if {
	msgs := _msgs({"subject": {"sha256": "c"}, "attestations": [_att(true, {"m": "pass"})]}, _prod)
	count(msgs) == 1
	some m in msgs
	contains(m, "is not this package")
}
