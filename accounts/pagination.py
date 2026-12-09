from rest_framework.pagination import CursorPagination


class IdCursorPagination(CursorPagination):
    """
    Pages by position in the primary key, not by row count. The cursor says
    "after id 1234", so a page costs the same however deep it is, and rows
    inserted while a client is paging never shift a row onto the next page
    or off it. OFFSET has neither property. The price: no page numbers and
    no total count.
    """

    page_size = 50
    page_size_query_param = 'page_size'
    max_page_size = 200


class NewestFirst(IdCursorPagination):
    ordering = '-id'


class OldestFirst(IdCursorPagination):
    ordering = 'id'


class ByCode(IdCursorPagination):
    ordering = 'code'
