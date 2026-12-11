"""Admin-only analytics downloads and weekly archive."""
from datetime import date, datetime, timedelta

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response

from admin_auth import authorized
from buildinfo import get_build_id
from config import settings
from local_work import run_local
from warehouse_analytics import ARCHIVE_NAME, MIME, MSK, archive_dir, manual_window, workbook


def install_warehouse_analytics(app, templates):
    @app.get("/admin/warehouse-analytics", include_in_schema=False)
    def page(request: Request):
        if not authorized(request,settings.admin_key):
            return RedirectResponse("/admin",status_code=303)
        today=datetime.now(MSK).date()
        folder=archive_dir(settings.warehouse_db)
        names=sorted((p.name for p in folder.iterdir() if ARCHIVE_NAME.fullmatch(p.name)
                      and p.is_file() and not p.is_symlink()),reverse=True) if folder.is_dir() else []
        return templates.TemplateResponse(request=request,name="warehouse_analytics.html",
            context={"build_id":get_build_id(),"start":today-timedelta(days=today.weekday()),
                     "end":today,"reports":names},headers={"Cache-Control":"no-store"})

    @app.get("/api/admin/warehouse-analytics.xlsx")
    async def download(request: Request,start: date,end: date):
        if not authorized(request,settings.admin_key):
            raise HTTPException(403,"Доступ запрещён")
        try:
            lower,upper=manual_window(start,end,datetime.now(MSK))
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        data=await run_local(workbook,settings.warehouse_db,lower,upper)
        return Response(data,media_type=MIME,headers={"Cache-Control":"no-store",
            "Content-Disposition":f'attachment; filename="warehouse-{start}-{end}.xlsx"'})

    @app.get("/api/admin/warehouse-analytics/archive/{name}")
    def archived(request: Request,name: str):
        if not authorized(request,settings.admin_key):
            raise HTTPException(403,"Доступ запрещён")
        if not ARCHIVE_NAME.fullmatch(name):
            raise HTTPException(404,"Отчёт не найден")
        path=archive_dir(settings.warehouse_db)/name
        if not path.is_file() or path.is_symlink():
            raise HTTPException(404,"Отчёт не найден")
        return FileResponse(path,media_type=MIME,filename=name,headers={"Cache-Control":"no-store"})
