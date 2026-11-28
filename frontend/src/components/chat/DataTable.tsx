interface DataTableProps {
  data: any[];
}

export default function DataTable({ data }: DataTableProps) {
  if (!data || data.length === 0) return null;
  
  // Rows are shown exactly as the query returned them. (Merging rows that share
  // a first-column value used to misalign the other columns.)
  const displayData = data;
  // Strip internal DB columns (e.g. _record_id) — never show underscore-prefixed columns
  const columns = Object.keys(displayData[0]).filter(col => !col.startsWith('_'));

  const formatCell = (value: any) =>
    typeof value === 'object' && value !== null ? JSON.stringify(value) : String(value ?? '');

  return (
    <div className="h-full overflow-auto scrollbar-custom bg-[#11141d]">
      <table className="w-full text-left border-collapse text-[13px] whitespace-nowrap">
        <thead>
          <tr>
            {columns.map(col => (
              <th key={col} className="text-left text-slate-400 font-medium py-3 px-4 border-b border-white/5 sticky top-0 bg-[#252b3d] whitespace-nowrap">
                {col}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {displayData.map((row, i) => (
            <tr key={i} className="even:bg-white/[0.02]">
              {columns.map(col => (
                <td key={col} className="py-3 px-4 border-b border-white/5 text-slate-300 whitespace-nowrap">
                  {formatCell(row[col])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
