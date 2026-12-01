import type { PriceRow } from "../types";
import { Money } from "./Money";

/** Price list: base price + 10% platform fee = total charged through HSP. */
export function PriceTable({
  rows,
  highlight,
  caption,
}: {
  rows: PriceRow[];
  highlight?: string | null;
  caption?: string;
}) {
  if (!rows.length) return <p className="muted">No price list</p>;
  return (
    <div className="table-wrap">
      <table className="table price-table">
        {caption && <caption className="sr-only">{caption}</caption>}
        <thead>
          <tr>
            <th scope="col">Item</th>
            <th scope="col" className="num">
              Price
            </th>
            <th scope="col" className="num">
              Fee
            </th>
            <th scope="col" className="num">
              Total
            </th>
            <th scope="col">Note</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={`${r.label}-${i}`} className={highlight && r.note === highlight ? "row-highlight" : undefined}>
              <th scope="row">{r.label}</th>
              <td className="num">
                <Money value={r.price} />
              </td>
              <td className="num muted">
                <Money value={r.fee} />
              </td>
              <td className="num">
                <Money value={r.total} strong />
              </td>
              <td>{r.note ? <code className="mono-sm">{r.note}</code> : <span className="muted">—</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
