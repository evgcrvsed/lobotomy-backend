from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status, Response
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.models import User
from backend.schemas.product import (
    ProductAdminResponse,
    ProductCreate,
    ProductResponse,
    ProductVisibilityUpdate,
)
from backend.services.auth_service import get_current_admin, get_optional_user
from backend.services.product_service import CollectionNotFoundError, ProductInOrdersError, ProductService
from backend.services.product_view_service import ProductViewService

router = APIRouter(prefix="/api/products", tags=["products"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
# Навешивается на изменяющие эндпоинты — пускает только админов
admin_only = [Depends(get_current_admin)]
# Кто пришёл, если он вошёл; гость — None. Нужен счётчику просмотров,
# чтобы не считать самого админа
OptionalUser = Annotated[User | None, Depends(get_optional_user)]


@router.get("/", response_model=list[ProductResponse])
async def list_products(db: DbDep, response: Response):
    response.headers["Cache-Control"] = "private, max-age=60"
    return await ProductService(db).list_all()


# важно: объявлен раньше "/{product_id}", иначе слово "slug" попытается стать числом
@router.get("/slug/{slug}", response_model=ProductResponse)
async def get_product_by_slug(slug: str, db: DbDep, response: Response, user: OptionalUser):
    product = await ProductService(db).get_by_slug(slug)
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    # Как у списка товаров: повторный заход на страницу товара в течение минуты
    # открывается без запроса к серверу. 404 сюда не доходит — его не кэшируем,
    # чтобы только что добавленный товар не «застрял» ненайденным.
    response.headers["Cache-Control"] = "private, max-age=60"

    # Этот запрос — он же счётчик просмотров. Отдельной отметки со страницы нет:
    # товар по адресу запрашивает только страница товара, поэтому «запросили» и
    # значит «открыли карточку». Отсюда два следствия:
    #  * минутный кэш выше работает и как защита от накрутки — повторное открытие
    #    той же карточки до сервера не доходит и второй раз не считается;
    #  * НЕ дёргать этот адрес ни для чего другого (подгрузка товара заранее,
    #    проверка корзины и т. п.) — каждый такой запрос молча завысит счётчик.
    #    Для этого есть "/{product_id}" ниже: он просмотров не считает.
    #
    # Ответ собираем ДО счётчика. Если прибавить не вышло, record_quietly
    # откатывает сессию, и после этого сам product читать уже нельзя (в async
    # это MissingGreenlet и 500) — а готовый ответ от базы больше не зависит.
    payload = ProductResponse.model_validate(product)
    # админ смотрит свои же карточки, проверяя правки, — это не интерес покупателей
    if user is None or not user.is_admin:
        await ProductViewService(db).record_quietly(product.id)
    return payload


@router.get("/{product_id}", response_model=ProductResponse)
async def get_product(product_id: int, db: DbDep):
    product = await ProductService(db).get_by_id(product_id)
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return product


# Карточка для формы редактирования в админке: то же, что "/{product_id}", плюс
# себестоимость. Отдельный адрес, а не «лишние поля, если спросил админ»: так
# публичный ответ одинаков для всех, и себестоимость в него не протечёт.
@router.get("/admin/{product_id}", response_model=ProductAdminResponse, dependencies=admin_only)
async def get_product_for_admin(product_id: int, db: DbDep):
    product = await ProductService(db).get_by_id(product_id)
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return product


# Изменяющие эндпоинты — админские, и отвечают админским видом: себестоимость,
# которую только что записали, приходит обратно вместе с остальными полями
@router.post("/", response_model=ProductAdminResponse, status_code=status.HTTP_201_CREATED, dependencies=admin_only)
async def create_product(data: ProductCreate, db: DbDep):
    try:
        return await ProductService(db).create(data)
    except CollectionNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


@router.put("/{product_id}", response_model=ProductAdminResponse, dependencies=admin_only)
async def update_product(product_id: int, data: ProductCreate, db: DbDep):
    try:
        product = await ProductService(db).update(product_id, data)
    except CollectionNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return product


@router.patch("/{product_id}/visibility", response_model=ProductAdminResponse, dependencies=admin_only)
async def set_product_visibility(product_id: int, data: ProductVisibilityUpdate, db: DbDep):
    product = await ProductService(db).set_hidden(product_id, data.is_hidden)
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return product


@router.delete("/{product_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=admin_only)
async def delete_product(product_id: int, db: DbDep):
    try:
        deleted = await ProductService(db).delete(product_id)
    except ProductInOrdersError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
