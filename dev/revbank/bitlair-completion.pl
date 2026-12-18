#!/usr/bin/perl -0pi
# Dev only: make tab completion behave like bank.bitlair.nl, which prints
# "(51 candidates; type more to narrow the list)" instead of a long list.
s{(\$readline->parse_and_bind\("set completion-ignore-case on"\);\n)}{$1
    \$attribs->{completion_display_matches_hook} = sub {
        my (\$matches, \$num, \$max) = \@_;
        if (\$num > 30) {
            print "\\n(\$num candidates; type more to narrow the list)\\n";
        } else {
            \$readline->display_match_list(\$matches);
        }
        \$readline->forced_update_display;
    };
} or die "bitlair-completion.pl: anchor not found\n";
