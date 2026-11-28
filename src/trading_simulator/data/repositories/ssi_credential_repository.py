from sqlalchemy.orm import Session

from trading_simulator.data.database.models import SSICredential


class SSICredentialRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self) -> SSICredential | None:
        return self._session.get(SSICredential, "ssi")

    def save(
        self,
        *,
        consumer_id_ciphertext: bytes | None,
        consumer_secret_ciphertext: bytes | None,
        private_key_path_ciphertext: bytes | None,
    ) -> SSICredential:
        record = self.get()
        if record is None:
            record = SSICredential(credential_id="ssi")
            self._session.add(record)
        record.consumer_id_ciphertext = consumer_id_ciphertext
        record.consumer_secret_ciphertext = consumer_secret_ciphertext
        record.private_key_path_ciphertext = private_key_path_ciphertext
        self._session.flush()
        return record
