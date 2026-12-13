# Mobile by default

Every screen is responsive and built mobile first: design for the phone, then widen.

- Check it at three sizes: phone 390x844, tablet 820x1180, desktop 1440x900.
- No sideways scroll. Nothing overlaps, nothing is cut off.
- Touch targets (buttons, links, inputs) are at least 44px high and wide.
- Body text is at least 12px (16px is better). The page has `<meta name="viewport" content="width=device-width, initial-scale=1">`.
- Use relative units, flex or grid, and media queries. Do not use fixed widths wider than the phone.
- A desktop-only tool needs a recorded PO decision that mentions mobile (`mobile: {required: false, decision: D-n}` in project.yaml).
