# Pytest progress dots can prefix the case marker. Compare the two arms, not their logs.
{ print > "/dev/stderr" }
/^[.]*PRA8_PAIR / {
    n++
    if (NF != 4 || length($2) != 64 || $2 !~ /^[0-9a-f]+$/ || seen[$2]++ ||
        $3 != (n == 2 ? "skip" : "run") || $4 !~ /^profile=/) {
        print "Invalid synthetic case record" > "/dev/stderr"
        invalid = 1
    }
    records = records (n == 1 ? "" : "\n") $2 " " $3
}
END {
    if (n != 4) {
        print "Expected four synthetic case records, got " (n+0) > "/dev/stderr"
        exit 1
    }
    if (invalid) exit 1
    reference = ENVIRON["PRA8_REFERENCE"]
    if (reference != "" && records != reference) {
        print "Mismatched event fingerprints or decisions" > "/dev/stderr"
        exit 1
    }
    print records
}
