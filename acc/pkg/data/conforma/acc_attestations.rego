# ACC attestation policy for Conforma (`ec validate input`) and `opa eval`
# (proposal 066 step 8).
#
# The same rules as acc/pkg/ec_policy.py:check_policy, in Rego, so a Tekton
# pipeline (Conforma) and `acc-pkg install` reach the same verdict.  The
# parameters are not here: they come from the YAML policy
# (policy/enterprise-contract*.yaml) as `data.rule_data`, so there is one
# place to say what a package must carry.
#
# input (built by acc/pkg/conforma.py:policy_input):
#   subject.sha256       digest of the package being judged ("" = unknown)
#   violations_in[]      failures found before the policy ran (a signed
#                        attestation whose signature did not verify)
#   attestations[]       {kind, sha256, predicate_type, data, verified, signer_identity}
#
# data.rule_data:
#   allow_empty_attestation_bundle, require_signed_attestations,
#   required_attestations[] {kind, predicate_type, require_verdict_pass}
#
# Every message matches the Python checker's text; the golden test in
# tests/pkg/test_conforma.py compares the two engines case by case.

package main

import rego.v1

default _rd := {}

_rd := data.rule_data

_required := object.get(_rd, "required_attestations", [])

_bundle := object.get(input, "attestations", [])

_pre := object.get(input, "violations_in", [])

_subject := object.get(object.get(input, "subject", {}), "sha256", "")

# The development escape hatch: no evidence and no earlier failure is fine.
_skip if {
	count(_bundle) == 0
	count(_pre) == 0
	object.get(_rd, "allow_empty_attestation_bundle", false) == true
}

_result(code, msg) := {"code": sprintf("acc.%s", [code]), "msg": msg}

# METADATA
# title: Earlier verification failures
# custom:
#   short_name: verification_failed
deny contains _result("verification_failed", msg) if {
	some msg in _pre
}

# METADATA
# title: Empty attestation bundle
# custom:
#   short_name: empty_bundle
deny contains _result("empty_bundle", "attestation bundle is empty") if {
	not _skip
	count(_bundle) == 0
	count(_pre) == 0
	count(_required) > 0
}

# The attestation judged for a kind: the first verified one, else the first.
_candidates(kind) := [a | some a in _bundle; a.kind == kind]

_best(kind) := a if {
	verified := [v | some v in _candidates(kind); object.get(v, "verified", false) == true]
	count(verified) > 0
	a := verified[0]
}

_best(kind) := a if {
	cands := _candidates(kind)
	count(cands) > 0
	count([v | some v in cands; object.get(v, "verified", false) == true]) == 0
	a := cands[0]
}

# METADATA
# title: Required attestation missing
# custom:
#   short_name: missing
deny contains _result("missing", sprintf("missing required attestation: %s", [r.kind])) if {
	not _skip
	some r in _required
	count(_candidates(r.kind)) == 0
}

_wrong_subject(a) if {
	_subject != ""
	a.sha256 != _subject
}

_unsigned(a) if {
	not _wrong_subject(a)
	object.get(_rd, "require_signed_attestations", false) == true
	object.get(a, "verified", false) != true
}

_usable(a) if {
	not _wrong_subject(a)
	not _unsigned(a)
}

# METADATA
# title: Attestation is about another artifact
# custom:
#   short_name: wrong_subject
deny contains _result("wrong_subject", msg) if {
	not _skip
	some r in _required
	a := _best(r.kind)
	_wrong_subject(a)
	msg := sprintf("%s: attestation subject %s... is not this package (%s...)",
		[r.kind, substring(a.sha256, 0, 12), substring(_subject, 0, 12)])
}

# METADATA
# title: Attestation is not signed
# custom:
#   short_name: unsigned
deny contains _result("unsigned", msg) if {
	not _skip
	some r in _required
	_unsigned(_best(r.kind))
	msg := sprintf("%s: attestation is not signed (the policy requires signed in-toto attestations)",
		[r.kind])
}

_type_mismatch(r, a) if {
	object.get(r, "predicate_type", "") != ""
	object.get(a, "predicate_type", "") != r.predicate_type
}

# METADATA
# title: Predicate type mismatch
# custom:
#   short_name: predicate_type
deny contains _result("predicate_type", msg) if {
	not _skip
	some r in _required
	a := _best(r.kind)
	_usable(a)
	_type_mismatch(r, a)
	msg := sprintf("%s: predicate_type mismatch (expected '%s', got '%s')",
		[r.kind, r.predicate_type, object.get(a, "predicate_type", "")])
}

_verdicts(a) := v if {
	v := object.get(object.get(a, "data", {}), "verdicts", {})
	is_object(v)
}

_needs_verdicts(r, a) if {
	object.get(r, "require_verdict_pass", false) == true
	_usable(a)
	not _type_mismatch(r, a)
}

# METADATA
# title: No eval verdicts recorded
# custom:
#   short_name: no_verdicts
deny contains _result("no_verdicts", sprintf("%s: no verdicts recorded in attestation data", [r.kind])) if {
	not _skip
	some r in _required
	a := _best(r.kind)
	_needs_verdicts(r, a)
	not _has_verdicts(a)
}

_has_verdicts(a) if count(_verdicts(a)) > 0

# METADATA
# title: A model did not pass
# custom:
#   short_name: verdict_not_pass
deny contains _result("verdict_not_pass", msg) if {
	not _skip
	some r in _required
	a := _best(r.kind)
	_needs_verdicts(r, a)
	_has_verdicts(a)
	bad := sort([m | some m, v in _verdicts(a); v != "pass"])
	count(bad) > 0
	# Python prints the sorted list with repr: ['a', 'b']
	msg := sprintf("%s: non-pass verdicts on models: ['%s']", [r.kind, concat("', '", bad)])
}
