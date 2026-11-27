COMPILE=ttx -f --recalc-timestamp
AWK=awk
PP=$(AWK) -f tools/pp.awk

all: FSEX302.ttf FSEX302-alt.ttf

FSEX302.ttf: FSEX-default.ttx
	$(COMPILE) -o $@ FSEX-default.ttx
# macOS only: install the font and refresh the font cache
#	cp $@ ~/Library/Fonts
#	atsutil databases -remove
	rm FSEX-default.ttx

FSEX302-alt.ttf: FSEX-alt.ttx
	$(COMPILE) -o $@ FSEX-alt.ttx
	rm FSEX-alt.ttx

FSEX-default.ttx: FSEX.ttx
	$(PP) FSEX.ttx > $@

FSEX-alt.ttx: FSEX.ttx
	$(AWK) -v D=ALT_LESSEQUAL -f tools/pp.awk FSEX.ttx > $@
