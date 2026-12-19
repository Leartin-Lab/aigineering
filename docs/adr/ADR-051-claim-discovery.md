# ADR-051. Discover work from required input names

Status: Accepted
Date: 2026-12-19

## Context

An open pull used to decode every Contract and project eligibility in declaration
order. Many Contracts can wait for the same absent input. Activation expressions
can include alternatives, and a matching name alone says nothing about the
required Asset identity, disclosure, qualification or available funding.

## Decision

Use the first mandatory input as a SQLite index key. Seek the no-input bucket
and keys present in the Asset name index, check the remaining names and exclude
definitive terminal facts. Preserve uncertain cases for the canonical projection.
Read the resulting IDs in declaration order and fetch Contracts as needed.
Keep explicit targets direct and complete custom ordering callbacks exhaustive.

SQLite maintains the expression index inside the write transaction. An old
read-only database without it can supply all IDs. A second mutable ready queue
would need to reproduce activation, review, recovery and funding transitions.
A lost wake or an unverified partial list cannot establish that a domain is idle.

## Consequences

The scan still visits distinct Asset names and may return all IDs. A high
fan-out, or many incompatible Workers, can limit the benefit. This is a
discovery snapshot. Work published later is visible on another pull.
Registration, current eligibility, disclosure and the signed SQLite claim
transaction retain their respective checks. Discovery reserves no resources.
