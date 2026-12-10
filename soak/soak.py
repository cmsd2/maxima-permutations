#!/usr/bin/env python3
"""Random-input cross-check of the permutations package against GAP.

Each batch generates random permutation groups, writes one Maxima script
and one GAP script that compute the same quantities for each group, runs
both, and compares the answers. Every check is its own statement inside
errcatch (Maxima) or CALL_WITH_CATCH (GAP), so one failure can't hide
others. A few checks need no GAP: their expected values come from this
script (permutation arithmetic) or from a theorem (an isomorphic copy of G
is isomorphic to G).

Usage:
    soak.py run --minutes 10 --jobs 4 --out out
    soak.py summary out/results.jsonl [examples]
"""

import argparse
import traceback
import json
import math
import os
import random
import re
import subprocess
import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from fractions import Fraction
from pathlib import Path

# The cycle index is evaluated with x[i] = the i-th prime; degrees reach 16
PRIMES = [p for p in range(2, 200) if all(p % d for d in range(2, p))][:40]

# Element-listing checks run up to these orders. Order, membership, orbits
# and the stabiliser chain don't list elements and run on every group.
T1_MAX = 5040  # most structure: centre, classes, series, Sylow, ...
T2_MAX = 720  # normal subgroups, quotients, element lists, products
T3_MAX = 120  # all subgroups, isomorphism search, the regular action

MAXIMA_TIMEOUT = 300  # seconds for one Maxima run of a batch
GAP_TIMEOUT = 600


# ---------------------------------------------------------------------------
# Permutations as tuples of images, 1-based: (2, 1, 3) maps 1 to 2.
# Composition reads right to left, as in the package: compose(s, t) = s∘t.


def pad(p, n):
    return tuple(p) + tuple(range(len(p) + 1, n + 1))


def identity(n):
    return tuple(range(1, n + 1))


def compose(s, t):
    n = max(len(s), len(t))
    s, t = pad(s, n), pad(t, n)
    return tuple(s[t[i] - 1] for i in range(n))


def inverse(p):
    r = [0] * len(p)
    for i, v in enumerate(p):
        r[v - 1] = i + 1
    return tuple(r)


def power(p, k):
    base = p if k >= 0 else inverse(p)
    r = identity(len(p))
    for _ in range(abs(k)):
        r = compose(r, base)
    return r


def cycles(p):
    seen, out = set(), []
    for start in range(1, len(p) + 1):
        if start in seen:
            continue
        c, i = [], start
        while i not in seen:
            seen.add(i)
            c.append(i)
            i = p[i - 1]
        if len(c) > 1:
            out.append(c)
    return out


def cycle_type(p):
    lengths = [len(c) for c in cycles(p)]
    lengths += [1] * (len(p) - sum(lengths))
    return sorted(lengths, reverse=True)


def sign(p):
    return -1 if sum(len(c) - 1 for c in cycles(p)) % 2 else 1


def element_order(p):
    return math.lcm(*[len(c) for c in cycles(p)]) if cycles(p) else 1


def conjugate(x, g):
    """g x g⁻¹"""
    return compose(g, compose(x, inverse(g)))


def commutator(x, y):
    """[x, y] = x⁻¹y⁻¹xy"""
    return compose(inverse(x), compose(inverse(y), compose(x, y)))


def random_perm(rng, n):
    p = list(range(1, n + 1))
    rng.shuffle(p)
    return tuple(p)


def closure(gens, n, cap):
    """The elements of the group the generators generate, or None past cap."""
    gens = [pad(g, n) for g in gens]
    e = identity(n)
    seen = {e}
    frontier = [e]
    while frontier:
        nxt = []
        for a in frontier:
            for g in gens:
                b = compose(g, a)
                if b not in seen:
                    seen.add(b)
                    if len(seen) > cap:
                        return None
                    nxt.append(b)
        frontier = nxt
    return sorted(seen)


def prime_factors(m):
    out, p = [], 2
    while p * p <= m:
        if m % p == 0:
            out.append(p)
            while m % p == 0:
                m //= p
        p += 1
    if m > 1:
        out.append(m)
    return out


# ---------------------------------------------------------------------------
# Random groups. Uniform random generators almost always give S_n or A_n,
# so most families build small structured groups instead.


def disjoint_cycles_perm(rng, n):
    points = list(range(1, n + 1))
    rng.shuffle(points)
    p = list(range(1, n + 1))
    i = 0
    while i < n:
        length = rng.choice([1, 2, 2, 3, 4])
        c = points[i : i + length]
        for a, b in zip(c, c[1:] + c[:1]):
            p[a - 1] = b
        i += length
    return tuple(p)


def cyclic_gens(m):
    return [tuple(list(range(2, m + 1)) + [1])]


def dihedral_gens(m):
    r = tuple(list(range(2, m + 1)) + [1])
    s = tuple([1] + list(range(m, 1, -1)))  # the reflection fixing 1
    return [r, s]


def shift(gens, by, n):
    """gens moved onto points by+1, ..., by+n"""
    return [tuple(range(1, by + 1)) + tuple(v + by for v in pad(g, n)) for g in gens]


def product(ga, na, gb, nb):
    n = na + nb
    return [pad(g, n) for g in ga] + shift(gb, na, nb), n


Q8 = [(2, 3, 4, 1, 8, 5, 6, 7), (5, 8, 7, 6, 3, 2, 1, 4)]
A4 = [(2, 3, 1, 4), (1, 3, 4, 2)]
S4 = [(2, 1, 3, 4), (2, 3, 4, 1)]
A5 = [(2, 3, 1, 4, 5), (1, 2, 4, 5, 3)]


def wreath_gens(k):
    """Z_2 wr Z_k on 2k points: swap the first pair, rotate the pairs."""
    n = 2 * k
    swap = (2, 1) + tuple(range(3, n + 1))
    rot = tuple(((i + 2) % n) + 1 for i in range(n))
    return [swap, rot], n


def random_group(rng):
    """(family, degree, generators)"""
    family = rng.choice(["random", "sparse", "sparse", "dihedral", "product", "named", "wreath", "subgroup"])
    if family == "random":
        n = rng.randint(2, 7)
        return family, n, [random_perm(rng, n) for _ in range(rng.randint(1, 2))]
    if family == "sparse":
        n = rng.randint(3, 9)
        return family, n, [disjoint_cycles_perm(rng, n) for _ in range(rng.randint(1, 3))]
    if family == "dihedral":
        m = rng.randint(3, 10)
        return family, m, dihedral_gens(m)
    if family == "wreath":
        gens, n = wreath_gens(rng.randint(2, 4))
        return family, n, gens
    if family == "named":
        name, gens, n = rng.choice([("Q8", Q8, 8), ("A4", A4, 4), ("S4", S4, 4), ("A5", A5, 5)])
        if rng.random() < 0.4:  # times a cyclic group
            m = rng.randint(2, 4)
            gens, n = product(gens, n, cyclic_gens(m), m)
            name += f"xZ{m}"
        return f"named:{name}", n, gens
    if family == "product":
        _, na, ga = random_group_small(rng)
        _, nb, gb = random_group_small(rng)
        gens, n = product(ga, na, gb, nb)
        return family, n, gens
    # A subgroup of a structured group, from a few random elements of it
    _, n, gens = random_group_small(rng)
    elems = closure(gens, n, T1_MAX)
    if elems:
        gens = [rng.choice(elems) for _ in range(rng.randint(1, 2))]
    return family, n, gens


def random_group_small(rng):
    kind = rng.choice(["sparse", "dihedral", "cyclic", "named"])
    if kind == "sparse":
        n = rng.randint(2, 5)
        return kind, n, [disjoint_cycles_perm(rng, n) for _ in range(rng.randint(1, 2))]
    if kind == "dihedral":
        m = rng.randint(3, 6)
        return kind, m, dihedral_gens(m)
    if kind == "cyclic":
        m = rng.randint(2, 6)
        return kind, m, cyclic_gens(m)
    name, gens, n = rng.choice([("Q8", Q8, 8), ("A4", A4, 4), ("S4", S4, 4)])
    return kind, n, gens


# ---------------------------------------------------------------------------
# Checks. Each is (name, maxima expression, reference, normaliser), where
# the reference is ("gap", GAP function body) or ("expect", value).


def mlist(p):
    """A list as both Maxima and GAP write it"""
    return "[" + ",".join(str(v) for v in p) + "]"


def invariant_factors(prime_powers):
    """GAP's abelian invariants (prime powers) as invariant factors d1 | d2 | ..."""
    by_prime = {}
    for q in prime_powers:
        if q > 1:
            by_prime.setdefault(prime_factors(q)[0], []).append(q)
    columns = [sorted(v, reverse=True) for v in by_prime.values()]
    k = max((len(c) for c in columns), default=0)
    out = []
    for i in range(k):
        out.append(math.prod(c[i] for c in columns if i < len(c)))
    return sorted(out)


def build_case(rng, case_id):
    family, n, gens = random_group(rng)
    gens = [pad(g, n) for g in gens] or [identity(n)]
    elems = closure(gens, n, T1_MAX)
    m = len(elems) if elems else None
    z = random_perm(rng, n)
    sigma = random_perm(rng, n)

    pre_m = ["kill(G, H, N, G2, G3, K, sx, sy, sz, ss)$", f"G : pgrp({','.join(mlist(g) for g in gens)})$"]
    pre_g = [
        f"SG := Group(List({mlist([list(g) for g in gens])}, PermList));",
        f"Sn := {n};",
        f"SZ := PermList({mlist(z)});",
    ]
    pre_m.append(f"sz : {mlist(z)}$")

    checks = []

    def gap(name, mx, gx, norm="id"):
        checks.append((name, mx, ("gap", gx), norm))

    def expect(name, mx, value, norm="id"):
        checks.append((name, mx, ("expect", value), norm))

    gap("order", "pgrp_order(G)", "return Size(SG);")
    gap("orbits", "pgrp_orbits(G)", "return OrbitsDomain(SG, [1..Sn]);", "orbits")
    gap("member", "pgrp_member_p(G, sz)", "return SZ in SG;")
    gap(
        "chain_product",
        'apply("*", map(lambda([c], length(second(c))), pgrp_stabiliser_chain(G)))',
        "return Size(SG);",
    )
    gap("orbit1", "sort(pgrp_orbit(G, 1))", "return SortedList(Orbit(SG, 1));")

    case = {
        "id": case_id,
        "family": family,
        "n": n,
        "gens": [list(g) for g in gens],
        "order": m,
        "pre_m": pre_m,
        "pre_g": pre_g,
        "checks": checks,
    }
    if m is None:
        return case

    x, y = rng.choice(elems), rng.choice(elems)
    pre_m += [f"sx : {mlist(x)}$", f"sy : {mlist(y)}$", f"ss : {mlist(sigma)}$", "H : pgrp_subgroup(G, [sx, sy])$"]
    pre_g += [f"SX := PermList({mlist(x)});", f"SY := PermList({mlist(y)});", "SH := Subgroup(SG, [SX, SY]);"]
    primes = prime_factors(m)

    # Permutation arithmetic, against this script
    k = rng.randint(-5, 7)
    expect("compose", "pgrp_compose(sx, sz)", list(compose(x, z)))
    expect("inverse", "pgrp_inverse(sz)", list(inverse(z)))
    expect("power", f"pgrp_power(sz, {k})", list(power(z, k)))
    expect("cycles", "pgrp_cycles(sz)", cycles(z))
    expect("cycle_type", "pgrp_cycle_type(sz)", cycle_type(z))
    expect("sign", "pgrp_sign(sz)", sign(z))
    expect("element_order", "pgrp_element_order(sz)", element_order(z))
    expect("conjugate", "pgrp_conjugate(sx, sz)", list(conjugate(x, z)))
    expect("commutator", "pgrp_commutator(sx, sz)", list(commutator(x, z)))
    expect("fixed_points", "pgrp_fixed_points(sz)", [i + 1 for i in range(n) if z[i] == i + 1])

    # Structure, against GAP
    gap("abelian_p", "pgrp_abelian_p(G)", "return IsAbelian(SG);")
    gap("cyclic_p", "pgrp_cyclic_p(G)", "return IsCyclic(SG);")
    gap("solvable_p", "pgrp_solvable_p(G)", "return IsSolvableGroup(SG);")
    gap("nilpotent_p", "pgrp_nilpotent_p(G)", "return IsNilpotentGroup(SG);")
    gap("simple_p", "pgrp_simple_p(G)", "return IsSimpleGroup(SG);")
    gap("centre", "pgrp_order(pgrp_centre(G))", "return Size(Centre(SG));")
    gap(
        "class_sizes",
        "sort(map(length, pgrp_conjugacy_classes(G)))",
        "return SortedList(List(ConjugacyClasses(SG), Size));",
    )
    gap(
        "derived_series",
        "map(pgrp_order, pgrp_derived_series(G))",
        "return List(DerivedSeriesOfGroup(SG), Size);",
    )
    gap(
        "lower_central_series",
        "map(pgrp_order, pgrp_lower_central_series(G))",
        "return List(LowerCentralSeriesOfGroup(SG), Size);",
        "series",
    )
    gap(
        "composition_factors",
        "block([s : map(pgrp_order, pgrp_composition_series(G))], "
        "sort(makelist(s[i] / s[i + 1], i, 1, length(s) - 1)))",
        "local ss; ss := List(CompositionSeries(SG), Size); "
        "return SortedList(List([1..Length(ss) - 1], i -> ss[i] / ss[i + 1]));",
    )
    gap(
        "sylow",
        f"map(lambda([p], [p, pgrp_sylow_count(G, p), pgrp_order(pgrp_sylow(G, p))]), {primes})",
        f"return List({primes}, p -> [p, Index(SG, Normalizer(SG, SylowSubgroup(SG, p))), "
        "Size(SylowSubgroup(SG, p))]);",
    )
    gap(
        "abelianisation",
        "pgrp_abelian_invariants(pgrp_quotient(G, pgrp_derived_subgroup(G)))",
        "return AbelianInvariants(SG);",
        "abelinv",
    )
    gap(
        "count_orbits",
        "[pgrp_count_orbits(G, 2), pgrp_count_orbits(G, 3)]",
        "return List([2, 3], k -> Sum(AsList(SG), g -> k^Length(CycleLengths(g, [1..Sn]))) / Size(SG));",
    )
    subs = ", ".join(f"cx[{i + 1}] = {PRIMES[i]}" for i in range(n))
    gap(
        "cycle_index",
        f"subst([{subs}], pgrp_cycle_index(G, cx))",
        f"local SP; SP := {PRIMES[:n]}; "
        "return Sum(AsList(SG), g -> Product(CycleLengths(g, [1..Sn]), l -> SP[l])) / Size(SG);",
    )
    gap("stabiliser1", "pgrp_order(pgrp_stabiliser(G, 1))", "return Size(Stabilizer(SG, 1));")
    gap(
        "sign_kernel",
        "pgrp_order(pgrp_kernel(pgrp_sign_hom(G)))",
        "return Number(AsList(SG), g -> SignPerm(g) = 1);",
    )
    gap(
        "order_profile",
        "pgrp_order_profile(G)",
        "return Collected(List(AsList(SG), Order));",
        "sorted",
    )
    gap("centraliser_x", "pgrp_order(pgrp_centraliser(G, [sx]))", "return Size(Centralizer(SG, SX));")
    gap("class_x", "length(pgrp_conjugacy_class(G, sx))", "return Size(ConjugacyClass(SG, SX));")
    gap(
        "normal_closure_xy",
        "pgrp_order(pgrp_normal_closure(G, [sx, sy]))",
        "return Size(NormalClosure(SG, SH));",
    )
    gap(
        "subgroup_h",
        "[pgrp_order(H), pgrp_order(pgrp_normaliser(G, H)), pgrp_normal_p(H, G), pgrp_index(G, H), "
        "pgrp_subgroup_p(H, G), pgrp_order(pgrp_centraliser(G, H))]",
        "return [Size(SH), Size(Normalizer(SG, SH)), IsNormal(SG, SH), Index(SG, SH), true, "
        "Size(Centralizer(SG, SH))];",
    )
    gap(
        "cosets",
        "[length(pgrp_left_cosets(G, H)), length(pgrp_right_cosets(G, H))]",
        "return [Index(SG, SH), Index(SG, SH)];",
    )
    if m and n >= 1:
        # The conjugate of G by sigma is isomorphic to G, by g -> sigma g sigma⁻¹
        expect(
            "hom_relabel",
            "block([gs : pgrp_generators(G), h], "
            "h : pgrp_hom(G, pgrp(map(lambda([g], pgrp_conjugate(g, ss)), gs)), "
            "map(lambda([g], pgrp_conjugate(g, ss)), gs)), "
            "[pgrp_order(pgrp_kernel(h)), pgrp_order(pgrp_image(h)), pgrp_hom_apply(h, sx)])",
            [1, m, list(conjugate(x, sigma))],
        )

    if m <= T2_MAX:
        expect(
            "composition_series_valid",
            "block([s : pgrp_composition_series(G)], "
            "is(pgrp_order(last(s)) = 1 and pgrp_order(first(s)) = pgrp_order(G) and "
            "every(lambda([a, b], pgrp_normal_p(b, a) and pgrp_order(a) > pgrp_order(b) and "
            "pgrp_simple_p(pgrp_quotient(a, b))), rest(s, -1), rest(s))))",
            True,
        )
        pre_m.append("N : pgrp_normal_closure(G, [sx, sy])$")
        pre_g.append("SN := NormalClosure(SG, SH);")
        gap(
            "normal_subgroups",
            "sort(map(pgrp_order, pgrp_normal_subgroups(G)))",
            "return SortedList(List(NormalSubgroups(SG), Size));",
        )
        gap(
            "elements",
            "pgrp_elements(G)",
            "return SortedList(List(AsList(SG), g -> ListPerm(g, Sn)));",
        )
        gap(
            "quotient",
            "block([Q : pgrp_quotient(G, N)], [pgrp_order(Q), pgrp_order(pgrp_centre(Q)), "
            "sort(map(length, pgrp_conjugacy_classes(Q))), pgrp_abelian_p(Q)])",
            "local SQ; SQ := Image(NaturalHomomorphismByNormalSubgroup(SG, SN)); "
            "return [Size(SQ), Size(Centre(SQ)), SortedList(List(ConjugacyClasses(SQ), Size)), IsAbelian(SQ)];",
        )
        gap(
            "quotient_hom",
            "block([f : pgrp_quotient_hom(G, N)], [pgrp_order(pgrp_kernel(f)), pgrp_order(pgrp_image(f))])",
            "return [Size(SN), Index(SG, SN)];",
        )
        gap(
            "sylow_subgroups",
            f"map(lambda([p], length(pgrp_sylow_subgroups(G, p))), {primes})",
            f"return List({primes}, p -> Index(SG, Normalizer(SG, SylowSubgroup(SG, p))));",
        )
        if rng.random() < 0.5 and n <= 6:
            _, nb, gb = random_group_small(rng)
            gb = [pad(g, nb) for g in gb]
            pre_m.append(f"K : pgrp({','.join(mlist(g) for g in gb)})$")
            pre_g.append(f"SK := Group(List({mlist([list(g) for g in gb])}, PermList));")
            gap(
                "direct_product",
                "block([P : pgrp_direct_product(G, K)], [pgrp_degree(P), pgrp_order(P), "
                "pgrp_order(pgrp_centre(P)), length(pgrp_conjugacy_classes(P))])",
                f"local SP; SP := DirectProduct(SG, SK); return [Sn + {nb}, Size(SP), Size(Centre(SP)), "
                "Length(ConjugacyClasses(SP))];",
            )
    if m <= T3_MAX:
        gap(
            "subgroups",
            "sort(map(pgrp_order, pgrp_subgroups(G)))",
            "return SortedList(List(AllSubgroups(SG), Size));",
        )
        gens2 = [conjugate(g, sigma) for g in gens]
        rng.shuffle(gens2)
        gens2.append(compose(gens2[0], gens2[-1]))
        pre_m.append(f"G2 : pgrp({','.join(mlist(g) for g in gens2)})$")
        expect("isomorphic_relabel", "pgrp_isomorphic_p(G, G2)", True)
        expect(
            "isomorphism_relabel",
            "block([f : pgrp_isomorphism(G, G2)], if f = false then false else "
            "[pgrp_order(pgrp_kernel(f)), pgrp_order(pgrp_image(f))])",
            [1, m],
        )
        gap(
            "regular",
            "block([R : pgrp_regular(G)], [pgrp_degree(R), pgrp_order(R), is(pgrp_orbits(R) = [makelist(i, i, 1, pgrp_order(G))])])",
            "return [Size(SG), Size(SG), true];",
        )
    return case


def add_pairs(cases, rng):
    """pgrp_isomorphic_p on pairs of different groups of the same order"""
    by_order = {}
    for c in cases:
        if c["order"] and c["order"] <= T3_MAX:
            by_order.setdefault(c["order"], []).append(c)
    for group in by_order.values():
        for a, b in zip(group, group[1:]):
            gens = ",".join(mlist(g) for g in b["gens"])
            a["pre_m"].append(f"G3 : pgrp({gens})$")
            a["pre_g"].append(f"SG3 := Group(List({mlist(b['gens'])}, PermList));")
            a["checks"].append(
                (
                    "isomorphic_pair",
                    "pgrp_isomorphic_p(G, G3)",
                    ("gap", "return IsomorphismGroups(SG, SG3) <> fail;"),
                    "id",
                )
            )


# ---------------------------------------------------------------------------
# Parsing both systems' printed values: nested lists of integers, rationals
# and booleans.

TOKEN = re.compile(r"\s*(\[|\]|,|true|false|-?\d+(?:/\d+)?)")


def parse_value(s):
    pos = 0

    def tok():
        nonlocal pos
        mt = TOKEN.match(s, pos)
        if not mt:
            raise ValueError(f"can't parse at {pos}: {s[pos : pos + 30]!r}")
        pos = mt.end()
        return mt.group(1)

    def value(t):
        if t == "[":
            out = []
            t = tok()
            if t == "]":
                return out
            while True:
                out.append(value(t))
                t = tok()
                if t == "]":
                    return out
                if t != ",":
                    raise ValueError(f"expected , in {s!r}")
                t = tok()
        if t == "true":
            return True
        if t == "false":
            return False
        if "/" in t:
            f = Fraction(t)
            return f.numerator if f.denominator == 1 else f
        return int(t)

    v = value(tok())
    if s[pos:].strip():
        raise ValueError(f"trailing text in {s!r}")
    return v


def jsonable(v):
    if isinstance(v, Fraction):
        return str(v)
    if isinstance(v, list):
        return [jsonable(a) for a in v]
    return v


def normalise(v, how, side):
    if how == "sorted":
        return sorted(v)
    if how == "orbits":
        return sorted(sorted(o) for o in v)
    if how == "series" and side == "gap":
        # GAP's lower central series of the trivial group is [1, 1]; the
        # package stops at the first repeat
        return [a for i, a in enumerate(v) if i == 0 or a != v[i - 1]]
    if how == "abelinv" and side == "gap":
        return invariant_factors(v)
    return v


# ---------------------------------------------------------------------------
# Scripts


MAXIMA_HEADER = r"""display2d : false$
linel : 1000000$
load("permutations")$
pgrp_perm_output : false$
soak_run(id, e) ::= buildq([id, e],
  block([soak__r, soak__t : elapsed_real_time()],
    print("SOAKSTART", id),
    soak__r : errcatch(e),
    if soak__r = [] then print("SOAKERR", id, elapsed_real_time() - soak__t, string(error))
    else print("SOAK", id, elapsed_real_time() - soak__t, string(first(soak__r)))))$
"""


def maxima_script(cases, skip):
    lines = [MAXIMA_HEADER]
    for c in cases:
        pending = [(name, mx) for name, mx, _, _ in c["checks"] if f"{c['id']}/{name}" not in skip]
        if not pending:
            continue
        lines += c["pre_m"]
        for name, mx in pending:
            lines.append(f'soak_run("{c["id"]}/{name}", {mx})$')
    lines.append('print("SOAKDONE")$')
    return "\n".join(lines) + "\n"


def gap_script(cases, out_path):
    lines = [
        "BreakOnError := false;",
        f'SoakOut := OutputTextFile("{out_path}", false);',
        "SetPrintFormattingStatus(SoakOut, false);",
        "SoakRun := function(id, f) local r;",
        "  r := CALL_WITH_CATCH(f, []);",
        '  if r[1] = true and Length(r) = 2 then PrintTo(SoakOut, "SOAK ", id, " ", String(r[2]), "\\n");',
        '  else PrintTo(SoakOut, "SOAKERR ", id, "\\n"); fi;',
        "end;",
    ]
    for c in cases:
        gap_checks = [(name, ref[1]) for name, _, ref, _ in c["checks"] if ref[0] == "gap"]
        if not gap_checks:
            continue
        lines += c["pre_g"]
        for name, body in gap_checks:
            lines.append(f'SoakRun("{c["id"]}/{name}", function() {body} end);')
    lines += ["CloseStream(SoakOut);", "QUIT;"]
    return "\n".join(lines) + "\n"


def run_maxima(cases, workdir, seed):
    """Run every check, restarting past any that hangs. id -> (status, secs, text)"""
    results, skip = {}, set()
    attempt = 0
    while True:
        attempt += 1
        script = workdir / f"batch_{seed}_{attempt}.mac"
        script.write_text(maxima_script(cases, skip))
        try:
            proc = subprocess.run(
                ["maxima", "--very-quiet", "-r", f'batchload("{script}")$ quit()$'],
                capture_output=True,
                text=True,
                timeout=MAXIMA_TIMEOUT,
            )
            out, timed_out = proc.stdout, False
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            timed_out = True
        started = None
        for line in out.splitlines():
            parts = line.split(" ", 3)
            if len(parts) < 2:  # cut off by a timeout
                continue
            if parts[0] == "SOAKSTART":
                started = parts[1]
            elif parts[0] in ("SOAK", "SOAKERR") and len(parts) >= 3:
                text = parts[3] if len(parts) > 3 else ""
                results[parts[1]] = ("ok" if parts[0] == "SOAK" else "error", float(parts[2]), text)
                skip.add(parts[1])
                started = None
        if not timed_out:
            if "SOAKDONE" not in out and started:
                results[started] = ("crash", None, out[-500:])
                skip.add(started)
                continue
            return results
        if started is None:  # hung before any check: give up on the batch
            return results
        results[started] = ("timeout", MAXIMA_TIMEOUT, "")
        skip.add(started)


def run_gap(cases, workdir, seed):
    out_path = workdir / f"batch_{seed}.gapout"
    script = workdir / f"batch_{seed}.g"
    script.write_text(gap_script(cases, out_path))
    subprocess.run(
        ["sage", "-gap", "-q", "-o", "4g", str(script)],
        capture_output=True,
        text=True,
        timeout=GAP_TIMEOUT,
        stdin=subprocess.DEVNULL,
    )
    results = {}
    if out_path.exists():
        for line in out_path.read_text().splitlines():
            parts = line.split(" ", 2)
            if parts[0] == "SOAK" and len(parts) == 3:
                results[parts[1]] = ("ok", parts[2])
            elif parts[0] == "SOAKERR" and len(parts) >= 2:
                results[parts[1]] = ("error", "")
    return results


def run_batch(seed, cases_per_batch, out_dir):
    rng = random.Random(seed)
    workdir = Path(out_dir) / "batches"
    workdir.mkdir(parents=True, exist_ok=True)
    cases = [build_case(rng, f"s{seed}c{i}") for i in range(cases_per_batch)]
    add_pairs(cases, rng)
    gap_results = run_gap(cases, workdir, seed)
    max_results = run_maxima(cases, workdir, seed)
    records = []
    for c in cases:
        for name, mx, ref, norm in c["checks"]:
            cid = f"{c['id']}/{name}"
            rec = {
                "seed": seed,
                "case": c["id"],
                "family": c["family"],
                "n": c["n"],
                "order": c["order"],
                "check": name,
                "repro": "\n".join(['load("permutations")$', "pgrp_perm_output : false$"] + c["pre_m"] + [mx + ";"]),
            }
            mstatus, secs, mtext = max_results.get(cid, ("not_run", None, ""))
            rec["secs"] = secs
            rec["maxima"] = mtext
            if ref[0] == "gap":
                gstatus, gtext = gap_results.get(cid, ("not_run", ""))
                rec["reference"] = gtext
                rec["reference_from"] = "gap"
            else:
                gstatus, gval = "ok", ref[1]
                rec["reference"] = json.dumps(jsonable(gval))
                rec["reference_from"] = "expect"
            if mstatus != "ok":
                rec["status"] = f"maxima_{mstatus}"
            elif gstatus != "ok":
                rec["status"] = f"gap_{gstatus}"
            else:
                try:
                    mv = normalise(parse_value(mtext), norm, "maxima")
                    gv = normalise(gval if ref[0] == "expect" else parse_value(gtext), norm, "gap")
                    rec["status"] = "ok" if mv == gv else "mismatch"
                except ValueError as e:
                    rec["status"] = "unparsed"
                    rec["detail"] = str(e)
            records.append(rec)
    return records


# ---------------------------------------------------------------------------


def cmd_run(args):
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results = out / "results.jsonl"
    deadline = time.time() + args.minutes * 60
    seed = args.seed
    counts = {}
    with ProcessPoolExecutor(max_workers=args.jobs) as pool, results.open("a") as f:
        running = {}
        while running or time.time() < deadline:
            while (
                len(running) < args.jobs
                and time.time() < deadline
                and (args.batches is None or seed < args.seed + args.batches)
            ):
                running[pool.submit(run_batch, seed, args.cases, str(out))] = seed
                seed += 1
            if not running:
                break
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for fut in finished:
                batch = running.pop(fut)
                try:
                    records = fut.result()
                except Exception:
                    counts["batch_failed"] = counts.get("batch_failed", 0) + 1
                    print(f"batch {batch} failed:\n{traceback.format_exc()}", flush=True)
                    continue
                for r in records:
                    f.write(json.dumps(r) + "\n")
                    counts[r["status"]] = counts.get(r["status"], 0) + 1
                f.flush()
                print(f"batch {batch}: {counts}", flush=True)
    print(json.dumps(counts))


def cmd_summary(args):
    rows = [json.loads(line) for line in open(args.results)]
    by = {}
    for r in rows:
        by.setdefault((r["check"], r["status"]), []).append(r)
    checks = sorted({r["check"] for r in rows})
    print(f"{len(rows)} checks over {len({r['case'] for r in rows})} groups")
    for check in checks:
        statuses = {s: len(v) for (c, s), v in by.items() if c == check}
        slow = max((r["secs"] or 0 for r in rows if r["check"] == check), default=0)
        print(f"  {check:28} {statuses}  slowest {slow:.2f}s")
    for (check, status), rs in sorted(by.items()):
        if status == "ok":
            continue
        print(f"\n== {check}: {status} ({len(rs)})")
        for r in rs[: args.examples]:
            print(f"-- {r['case']} {r['family']} n={r['n']} order={r['order']}")
            print(f"   maxima:    {r['maxima'][:300]}")
            print(f"   reference: {r['reference'][:300]} ({r['reference_from']})")
            print("   " + r["repro"].replace("\n", "\n   "))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--minutes", type=float, default=10)
    run.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    run.add_argument("--cases", type=int, default=12, help="groups per batch")
    run.add_argument("--seed", type=int, default=1)
    run.add_argument("--batches", type=int, help="stop after this many batches")
    run.add_argument("--out", default="out")
    run.set_defaults(func=cmd_run)
    summary = sub.add_parser("summary")
    summary.add_argument("results")
    summary.add_argument("examples", type=int, nargs="?", default=3)
    summary.set_defaults(func=cmd_summary)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
