# Pluralized count formatting helper

Add a public helper `pluralize` to the `click.utils` module.

It takes an integer count, a singular noun and an optional plural noun, and returns the count followed
by a space and the noun. The singular noun is used when the count is exactly one. For any other count the
explicit plural noun is used when one is given; otherwise an `s` is appended to the singular noun.

Examples: a count of one with "file" gives "1 file", a count of three with "file" gives "3 files", and a
count of two with "child" and "children" gives "2 children".

Existing Click behaviour and tests must remain unchanged.
