idf_component_register(SRCS "main.c" INCLUDE_DIRS "."
                       PRIV_REQUIRES bt esp_wifi esp_event esp_timer nvs_flash esp_driver_usb_serial_jtag)
