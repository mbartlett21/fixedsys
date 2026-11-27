# Minimal stand-in for `cpp` on FSEX.ttx: handles #ifdef, #ifndef, #else and
# #endif (nesting allowed) and drops the directive lines. Nothing else is
# expanded.
#
#   awk -v D="ALT_LESSEQUAL" -f tools/pp.awk FSEX.ttx > FSEX-alt.ttx
#
# D is a space-separated list of defined names.

BEGIN {
    n = split(D, names, " ")
    for (i = 1; i <= n; i++) defined[names[i]] = 1
    depth = 0
    active[0] = 1
}

/^[ \t]*#[ \t]*(ifdef|ifndef)[ \t]/ {
    word = $1 == "#" ? $2 : substr($1, 2)
    name = $1 == "#" ? $3 : $2
    cond = (name in defined)
    if (word == "ifndef") cond = !cond
    depth++
    taken[depth] = cond
    active[depth] = active[depth - 1] && cond
    next
}

/^[ \t]*#[ \t]*else([ \t]|$)/ {
    if (depth == 0) { print FILENAME ":" NR ": #else without #if" > "/dev/stderr"; exit 1 }
    active[depth] = active[depth - 1] && !taken[depth]
    next
}

/^[ \t]*#[ \t]*endif([ \t]|$)/ {
    if (depth == 0) { print FILENAME ":" NR ": #endif without #if" > "/dev/stderr"; exit 1 }
    depth--
    next
}

active[depth] { print }

END {
    if (depth != 0) { print FILENAME ": unterminated #if" > "/dev/stderr"; exit 1 }
}
