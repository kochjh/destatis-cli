# Examples

Each folder holds one finished analysis: `reproduce.sh` downloads the tables with
`destatis` and `chart.py` checks the data and draws the chart.

| Folder | Question | Tables |
| --- | --- | --- |
| [`prices`](prices) | What got more expensive since 2020, and what got cheaper? | 61111-0004, 61111-0002 |
| [`wind-solar`](wind-solar) | When did wind and solar overtake fossil power? | 43312-0001, 43311-0002 |
| [`emissions`](emissions) | Who cut greenhouse gas emissions since 2000? | 85111-0004 |

To run one you need [uv](https://docs.astral.sh/uv/) and a free
[GENESIS-Online account](https://genesis.destatis.de/):

```bash
export GENESIS_TOKEN='your-api-token'
examples/prices/reproduce.sh
```

A `.env` file in the directory you run it from works too. Results can change when
Destatis publishes new months or revises data.

## Notes on the data

- **Prices:** price indices, not shelf prices, and not weighted by how much people
  spend on an item. Two of 275 items (long-distance coach, taxi) are withheld and
  left out.
- **Wind and solar:** grid feed-in, so solar power used where it is produced is
  missing. Lignite is withheld in the feed-in table; its net generation from
  43311-0002 is used instead.
- **Emissions:** air emission accounts. They cover German residents, including their
  ships and aircraft abroad, so totals differ slightly from the national inventory.

The charts use the [Inter](https://rsms.me/inter/) typeface (SIL Open Font License,
see [`fonts/LICENSE.txt`](fonts/LICENSE.txt)). Data: © Statistisches Bundesamt
(Destatis), [dl-de/by-2-0](https://www.govdata.de/dl-de/by-2-0).
