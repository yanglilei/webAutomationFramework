"""按管理列表允许的列生成稳定的分页顺序。"""


def table_order_by(order, columns, default, id_column="id"):
    if order:
        field, descending = order
        column = columns.get(field)
        if column is not None:
            direction = "DESC" if descending else "ASC"
            tie_breaker = f", {id_column} DESC" if column != id_column else ""
            return f" ORDER BY {column} {direction}{tie_breaker}"
    return " ORDER BY " + default


def restrict_table_ids(clauses, args, ids, column="id"):
    if ids is not None:
        marks = ", ".join("?" for _ in ids)
        clauses.append(f"{column} IN ({marks})" if ids else "1=0")
        args.extend(ids)
