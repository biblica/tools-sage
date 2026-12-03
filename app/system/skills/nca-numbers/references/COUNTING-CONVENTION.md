# NCA numeric counting convention, version 2.0

NCA checks **numbers that state a quantity or a date**: twelve men, 200 years, five liters,
a third of a hin, half an hour, on the fourteenth day of the first month. A number must be
written as a number (a numeral or number word) and express a quantity of something. One convention decides which
words count and what value each gets. SAGE's own number data is built with the same
convention, so a difference SAGE later finds is a translation question and never a
difference in counting rules.

Not counted: a word that only implies a number ("tithe", "twice", "double", "sevenfold"); how
often something happens ("seven times", "three times a year"); a fraction of a group or place
rather than of a measure or time ("a third of the city", "half the tribe"); a number in a title
("commanders of thousands", "captain of fifty"); a pronoun or idiom
("should one walk", "one of you will", "no one"); a rank or sequence ("the first one", "a third
time", "first of all"); "both"; "a pair"; and indefinite plurals ("thousands", "tens of
thousands").

Return every counted number as a value plus one kind:

| Kind | Use for |
|---|---|
| `CARDINAL` | quantities: counts, amounts, ages, measures, durations, and numbers inside dates |
| `ORDINAL` | an ordinal inside a date or time: "the seventh month", "the third day", "the ninth hour" |
| `FRACTION` | a part of a measure or time unit: half a hin, a third of a shekel, half an hour |
| `PERCENT` | a percentage or "out of a hundred" |
| `APPROX` | a quantity marked as approximate: about 3000, some forty |

## Rules

1. Count every quantity or date number written as a word or numeral, in reading order,
   preserving repeats.
2. A cardinal counts when it states how many or how much: "twelve men" is 12, "seven of every
   kind" is 7, "forty days" is 40. "One" counts only with the thing it numbers: "one man",
   "one log of oil", "in one day" are 1; "one of you", "one is no more", "should one walk",
   "the one who", "no one", "one another" are not counted.
3. An ordinal counts only inside a date or time of day: "on the fourteenth day of the first
   month" is 14, 1; "in the second year of Darius" is 2; "the six hundredth year" is 600.
   Rank and sequence ordinals are not counted: "the first one", "a fifth son", "a third time",
   "the third captain", "first of all".
4. Dates count each part separately, in reading order.
5. Frequency and implied numbers are not counted: "seven times", "three times a year", "twice",
   "once", "double", "sevenfold", "a hundredfold", "tithe". A stated product is one quantity:
   "ten thousand times ten thousand" is 100000000.
6. Fractions count only as a part of a measure or time unit named with the fraction, as exact
   rationals: "half a hin" is 1/2, "a third of a shekel" is 1/3, "half an hour" is 1/2
   (`FRACTION`). "A third of the city", "half the tribe", "the half-tribe of Manasseh", "a tenth of
   all" are not counted. A fraction of something already stated, with no measure named beside it,
   is not counted: "a tenth of an ephah, half of it in the morning and half in the evening" is
   1/10 only; "half as much" is not counted. A number of fraction measures counts the measures:
   "three-tenths of an ephah" is 3.
7. A compound that names one quantity is one value: "a cubit and a half" is 3/2, "two and a
   half" is 5/2, "forty-two thousand three hundred sixty" is 42360. A count followed by half of
   the same thing is one compound, even when the half is written as its own phrase: "nine and a
   half tribes" and "nine tribes and the half-tribe" are both 19/2; "two tribes and half a tribe"
   is 5/2. Only a half standing alone ("the half-tribe of Manasseh") is not counted.
8. Separate quantities stay separate: "two or three" is 2, 3; "two or three thousand" is 2000,
   3000.
9. "A thousand", "a hundred" are 1000, 100; the indefinite article alone ("a man") is not a
   number.
10. Approximate quantities count at their stated value: "about three thousand" is 3000
    (`APPROX`).
11. Do not count indefinite plurals without a number ("thousands", "hundreds", "tens of
    thousands"), "both", "a pair", numbers that are part of a proper name (Kiriath Arba, Three
    Taverns), verse or chapter numbers, note callers, or cross-references.
12. A number that names a military or official unit in a title is not counted, singular or
    plural, written as a phrase or one word: "commanders of thousands and of hundreds",
    "captain of fifty", "officials over tens", "a commander of a thousand", "jefes de mil",
    "сотник". A number of such officers still counts: "two captains of fifty" is 2; "a
    thousand officers" is 1000. The men of such a unit count at the unit's number: in "a
    captain of fifty with his fifty" only "his fifty" counts (50); "two captains of fifty with
    their fifties" is 2, 50, where the 50 is "their fifties", not the title. A named group of
    warriors is not a unit title and counts at its number: "the Three" is 3, "the Thirty" is
    30, also in "chief of the Three" or "leader of the Thirty".
13. Numerals in any script count at their value; digit grouping and decimal marks follow the
    supplied parsing conventions.

## Examples

| Text | Values | Kinds |
|---|---|---|
| On the first day of the seventh month | 1, 7 | ORDINAL, ORDINAL |
| He sent twelve men | 12 | CARDINAL |
| He did it twice | — | — |
| seven times a year | — | — |
| a third of the city | — | — |
| half a hin of wine | 1/2 | FRACTION |
| a cubit and a half long | 3/2 | CARDINAL |
| about three thousand men | 3000 | APPROX |
| one of my brothers came | — | — |
| the first one married | — | — |
| bore Jacob a fifth son | — | — |
| both of them went | — | — |
| a tenth of an ephah | 1/10 | FRACTION |
| a tenth of an ephah, half in the morning and half at night | 1/10 | FRACTION |
| the half-tribe of Manasseh | — | — |
| nine tribes and the half-tribe | 19/2 | CARDINAL |
| commanders of thousands and commanders of hundreds | — | — |
| a captain of fifty | — | — |
| a captain of fifty with his fifty | 50 | CARDINAL |
| two captains of fifty with their fifties | 2, 50 | CARDINAL, CARDINAL |
| Abishai was chief of the Three | 3 | CARDINAL |
| a leader of the Thirty | 30 | CARDINAL |
| Saul has slain his thousands | — | — |
| двічі | — | — |
| другого місяця | 2 | ORDINAL |
| півтора ліктя | 3/2 | CARDINAL |
| близько трьох тисяч | 3000 | APPROX |
| половина племені Манасії | — | — |
| два з половиною коліна | 5/2 | CARDINAL |
| capitanes de cien hombres | — | — |
| la mitad por la mañana | — | — |
| un pour cent | 1 | PERCENT |
| in Kiriath Arba lived nine | 9 | CARDINAL |
