from concurrent.futures import ThreadPoolExecutor
from datetime import date, time, timedelta

from django.contrib.auth.models import User
from django.db import close_old_connections
from django.test import override_settings, skipUnlessDBFeature
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from core.models import BloqueoHorario, Cita, Clinica, Paciente, Servicio, StaffProfile


class PublicBookingSetupMixin:
    def setUp(self):
        self.mauricio = User.objects.create_user(
            username="mauricio",
            first_name="Edgar Mauricio",
            last_name="Medina Cruz",
        )
        self.kitzia_homonima = User.objects.create_user(
            username="asistente",
            first_name="Kitzia",
            last_name="Auxiliar",
        )
        self.kitzia = User.objects.create_user(
            username="kitzia",
            first_name="Kitzia",
            last_name="Prueba",
        )
        StaffProfile.objects.create(user=self.mauricio, rol="fisioterapeuta")
        StaffProfile.objects.create(user=self.kitzia_homonima, rol="recepcion")
        StaffProfile.objects.create(user=self.kitzia, rol="fisioterapeuta")
        self.clinica = Clinica.objects.create(
            nombre="FisioNerv",
            direccion="Direccion de prueba",
            propietario=self.mauricio,
        )
        self.servicio = Servicio.objects.create(
            clinica=self.clinica,
            nombre="Valoración",
            descripcion="Valoración inicial",
            duracion=timedelta(hours=1),
            precio="500.00",
        )
        self.fecha = date.today() + timedelta(days=7)

    def payload(self, *, hora="09:00", telefono="2711234567"):
        return {
            "nombre": "Paciente Prueba",
            "telefono": telefono,
            "servicio_id": self.servicio.id,
            "fecha": self.fecha.isoformat(),
            "hora_inicio": hora,
        }

    def crear_cita(self, profesional, *, inicio=time(9), termina=time(10)):
        paciente = Paciente.objects.create(
            clinica=self.clinica,
            nombres="Paciente Existente",
            apellido_pat="",
            telefono="2710000000",
        )
        return Cita.objects.create(
            paciente=paciente,
            servicio=self.servicio,
            profesional=profesional,
            fecha=self.fecha,
            hora_inicio=inicio,
            hora_termina=termina,
            precio=self.servicio.precio,
            monto_final=self.servicio.precio,
        )


@override_settings(PUBLIC_BOOKING_PROFESSIONALS=("mauricio", "kitzia"))
class PublicBookingTests(PublicBookingSetupMixin, APITestCase):
    def test_agenda_separa_ocupaciones_por_profesional(self):
        self.crear_cita(self.mauricio)

        response = self.client.get(
            "/api/public/agenda/",
            {"fecha": self.fecha.isoformat()},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["agendas"]), 2)
        self.assertEqual(len(response.data["agendas"][0]["ocupaciones"]), 1)
        self.assertEqual(response.data["agendas"][1]["ocupaciones"], [])

    def test_asigna_por_prioridad_y_agota_la_capacidad(self):
        primera = self.client.post(
            "/api/public/citas/",
            self.payload(),
            format="json",
        )
        segunda = self.client.post(
            "/api/public/citas/",
            self.payload(telefono="2711234568"),
            format="json",
        )
        tercera = self.client.post(
            "/api/public/citas/",
            self.payload(telefono="2711234569"),
            format="json",
        )

        self.assertEqual(primera.status_code, 201)
        self.assertEqual(primera.data["profesional"], self.mauricio.id)
        self.assertEqual(segunda.status_code, 201)
        self.assertEqual(segunda.data["profesional"], self.kitzia.id)
        self.assertEqual(tercera.status_code, 409)
        self.assertEqual(Cita.objects.count(), 2)

    def test_bloqueo_de_mauricio_asigna_a_kitzia(self):
        BloqueoHorario.objects.create(
            profesional=self.mauricio,
            fecha=self.fecha,
            hora_inicio=time(8, 30),
            hora_termina=time(10, 30),
        )

        response = self.client.post(
            "/api/public/citas/",
            self.payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["profesional"], self.kitzia.id)

    def test_detecta_solapamientos_por_duracion(self):
        self.crear_cita(self.mauricio, inicio=time(9, 30), termina=time(10, 30))
        self.crear_cita(self.kitzia, inicio=time(9, 30), termina=time(10, 30))

        response = self.client.post(
            "/api/public/citas/",
            self.payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 409)

    def test_requiere_un_profesional_libre_durante_todo_el_servicio(self):
        self.servicio.duracion = timedelta(hours=2)
        self.servicio.save(update_fields=["duracion"])
        self.crear_cita(self.mauricio, inicio=time(9), termina=time(10))
        self.crear_cita(self.kitzia, inicio=time(10), termina=time(11))

        response = self.client.post(
            "/api/public/citas/",
            self.payload(),
            format="json",
        )

        self.assertEqual(response.status_code, 409)

@override_settings(PUBLIC_BOOKING_PROFESSIONALS=("mauricio", "kitzia"))
class PublicBookingConcurrencyTests(PublicBookingSetupMixin, APITransactionTestCase):
    reset_sequences = True

    @skipUnlessDBFeature("has_select_for_update")
    def test_reservas_simultaneas_usan_profesionales_distintos(self):
        def reservar(telefono):
            close_old_connections()
            try:
                return APIClient().post(
                    "/api/public/citas/",
                    self.payload(telefono=telefono),
                    format="json",
                )
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(reservar, ["2711234567", "2711234568"]))

        self.assertEqual(sorted(response.status_code for response in responses), [201, 201])
        self.assertEqual(
            set(Cita.objects.values_list("profesional_id", flat=True)),
            {self.mauricio.id, self.kitzia.id},
        )
