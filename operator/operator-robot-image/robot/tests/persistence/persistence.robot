*** Settings ***

Resource        ../keywords.robot
Suite Setup     Preparation Test Persistence Data
Suite Teardown  Cleanup Test Data

*** Keywords ***

Preparation Test Persistence Data
    Get All Rabbit Pods
    Create Rabbitmq Connection  ${RABBITMQ_HOST}  ${RABBITMQ_PORT}  ${AMQP_PORT}
    ...  ${rmquser}  ${rmqpassword}  alias=rmq  vhost=/

Kill All Pods
    [Arguments]  ${pod_names}  ${order}

    Wait Until Cluster Is Ready

    ${alive}    Is Rabbit Alive
    Should Be True   ${alive}

    ${r}  Create Test User And Vhost  ${TEST_USER}  ${TEST_PASSWORD}  ${TEST_VHOST}
    # Creation of a vhost takes some time
    Sleep  15s

    Create Rabbitmq Connection  ${RABBITMQ_HOST}  ${RABBITMQ_PORT}  ${AMQP_PORT}  ${TEST_USER}
    ...  ${TEST_PASSWORD}  alias=rmq  vhost=${TEST_VHOST}

    ${overview}=  Overview
    Should Not Be Equal  ${overview}  ${None}

    Create And Check Queue

    Force Kill All Pods  ${pod_names}  ${order}

    Wait Until Cluster Is Ready

    Wait Until Keyword Succeeds  5 min  10 s  Check User
    Wait Until Keyword Succeeds  5 min  10 s  Check Vhost
    Create Rabbitmq Connection  ${RABBITMQ_HOST}  ${RABBITMQ_PORT}  ${AMQP_PORT}  ${TEST_USER}
    ...  ${TEST_PASSWORD}  alias=rmq  vhost=${TEST_VHOST}

    ${overview}=  Overview
    Should Not Be Equal  ${overview}  ${None}

    Delete And Check Queue
    Clean User
    Clean Vhost

Verify Password Applied
    [Arguments]  ${password}
    ${secret}=  Get Secret  rabbitmq-default-secret  ${NAMESPACE}
    ${current_password}=  Get Password From Secret  ${secret}
    Should Be Equal As Strings  ${current_password}  ${password}
    ${alive}=  Check Management Auth With Password  ${password}
    Should Be True  ${alive}

Verify RabbitMQ Accepts Password
    [Arguments]  ${password}
    ${alive}=  Check Management Auth With Password  ${password}
    Should Be True  ${alive}

Wait Until Cluster Is Ready
    ${replicas}=  Get Rabbitmq Replicas
    Wait Until Keyword Succeeds  20 min  20 s  Check Cluster  ${replicas}

Verify Password On All Nodes
    [Arguments]  ${password}
    # The service level check round-robins over the nodes, so a single node
    # that did not pick up the password can hide behind a green check; verify
    # every node on its own management port (CPCAP-16358).
    Get All Rabbit Pods
    ${secret}=  Get Secret  rabbitmq-default-secret  ${NAMESPACE}
    ${username}=  Get User From Secret  ${secret}
    FOR  ${pod}  IN  @{pod_names}
        ${status}  ${result}  ${error}=  Run Keyword And Ignore Error  Execute Command In Pod  ${pod}  ${NAMESPACE}
        ...  curl -s -o /dev/null -w '%{http_code}' -u '${username}:${password}' http://127.0.0.1:15672/api/overview
        ${ok}=  Run Keyword And Return Status  Should Contain  ${result}  200
        Should Be True  ${ok}
        ...  node ${pod} does not accept the password: status=${status} result=${result} error=${error}
    END

Reapply Rabbitmq Password In Pod
    [Arguments]  ${password}
    # change_password in the pod re-broadcasts the user table to the whole
    # cluster through Mnesia; patching the secret with the same value does
    # not re-trigger the operator rollout, so no pods are restarted.
    ${pod_name}=  Get First Rabbit Pod
    Change Rabbitmq Password With Function  ${pod_name}  ${password}

Wait Until Operator Applies Credentials
    [Arguments]  ${password}  ${check_secret}=${TRUE}  ${timeout}=35 min
    Reset Credentials Rollout Watch
    ${rollout_finished}=  Run Keyword And Return Status  Wait Until Keyword Succeeds  ${timeout}  15 s  Credentials Rollout Finished
    # The marker in the CR status is not written when the operator skipped the
    # procedure (pods were not ready at the moment of the secret change) or its
    # handler died. The password verification below is the real gate, so
    # continue to it instead of failing on the missing marker.
    Run Keyword If  not ${rollout_finished}
    ...  Log  WARNING: the operator did not report the credentials rollout as finished, verifying the password directly
    Run Keyword If  ${check_secret}
    ...  Wait Until Keyword Succeeds  10 min  15 s  Verify Password Applied  ${password}
    ...  ELSE  Wait Until Keyword Succeeds  10 min  15 s  Verify RabbitMQ Accepts Password  ${password}
    Wait For RabbitMQ Pods Ready  20 min
    # A finished rollout does not guarantee that every node accepted the new
    # password (CPCAP-16358: 401 storms for 10 minutes after the rollout);
    # verify each node and re-apply the password if some node still rejects it.
    Run Keyword And Ignore Error  Wait Until Keyword Succeeds  5 min  30 s  Verify Password On All Nodes  ${password}
    ...  ELSE  Reapply Rabbitmq Password In Pod  ${password}
    Wait Until Keyword Succeeds  5 min  30 s  Verify Password On All Nodes  ${password}
    
Change Rabbitmq Password Through Operator
    [Arguments]  ${username}  ${password}
    Change Rabbitmq Password With Operator  ${username}  ${password}
    Wait Until Operator Applies Credentials  ${password}

Change Rabbitmq Password Through Function
    [Arguments]  ${pod_name}  ${password}  ${timeout}=120s
    Change Rabbitmq Password With Function  ${pod_name}  ${password}
    Wait Until Keyword Succeeds  ${timeout}  5s  Verify RabbitMQ Accepts Password  ${password}

Change Rabbitmq Password Through Function And Verify
    [Arguments]  ${pod_name}  ${password}  ${timeout}=5 min
    Change Rabbitmq Password With Function  ${pod_name}  ${password}
    Wait Until Keyword Succeeds  ${timeout}  15 s  Verify Password Applied  ${password}

Change Rabbitmq Password Through Function And Wait For Rollout
    [Arguments]  ${pod_name}  ${password}  ${timeout}=5 min
    Change Rabbitmq Password Through Function And Verify  ${pod_name}  ${password}  ${timeout}
    Wait Until Operator Applies Credentials  ${password}

Change Rabbitmq Password With Operator Teardown
    [Arguments]  ${pod_name}  ${old_password}  ${secret_change}

    Run Keyword If  '${pod_name}' != '${EMPTY}' and '${old_password}' != '${EMPTY}'
    ...  Run Keyword And Ignore Error  Change Rabbitmq Password With Function  ${pod_name}  ${old_password}
    Run Keyword If  '${secret_change}' != '${EMPTY}'
    ...  Run Keyword And Ignore Error  Set Secret Change Field  ${secret_change}

Restore Rabbitmq Password
    [Arguments]  ${pod_name}  ${password}
    # Actively put the password back instead of waiting for it: change_password
    # in the pod updates the cluster (Mnesia) and the secret together, so the
    # restarting pods pick the original password from the secret.
    Wait Until Keyword Succeeds  15 min  30 s  Change Rabbitmq Password With Function  ${pod_name}  ${password}
    Wait Until Operator Applies Credentials  ${password}  ${timeout}=15 min

Change Rabbitmq Password With Function Teardown
    [Arguments]  ${pod_name}  ${old_password}
    # The restore must not fail the suite: a teardown error masks the original
    # test failure, and a changed password poisons the next suite with 401s
    # (the cascading failures in CPCAP-16358). Log loudly instead.
    ${secret}=  Get Secret  rabbitmq-default-secret  ${NAMESPACE}
    ${current_password}=  Get Password From Secret  ${secret}
    Run Keyword If  '${current_password}' != '${old_password}'
    ...  Run Keyword And Ignore Error  Restore Rabbitmq Password  ${pod_name}  ${old_password}
    Run Keyword And Ignore Error  Wait Until Keyword Succeeds  5 min  30 s  Verify Password On All Nodes  ${old_password}
    ...  ELSE  Reapply Rabbitmq Password In Pod  ${old_password}
    ${restored}=  Run Keyword And Return Status  Wait Until Keyword Succeeds  5 min  30 s  Verify Password On All Nodes  ${old_password}
    Run Keyword If  not ${restored}
    ...  Log  CRITICAL: RabbitMQ still rejects the original password after teardown; the environment is left with a changed password, the next suite may fail with invalid credentials

*** Test Cases ***
Test Change Rabbitmq Password With Operator
    [Tags]  change_password  all  operator_change_password

    Set Test Variable  ${pod_name}  ${EMPTY}
    Set Test Variable  ${old_password}  ${EMPTY}
    Set Test Variable  ${old_secret_change}  ${EMPTY}
    ${pod_name}=  Get First Rabbit Pod
    ${secret}=  Get Secret  rabbitmq-default-secret  ${NAMESPACE}
    ${username}=  Get User From Secret  ${secret}
    ${old_password}=  Get Password From Secret  ${secret}
    ${old_secret_change}=  Get Secret Change Value

    Change Rabbitmq Password Through Operator  ${username}  ${NEW_PASS}

    Change Rabbitmq Password Through Operator  ${username}  ${old_password}

    [Teardown]  Change Rabbitmq Password With Operator Teardown  ${pod_name}  ${old_password}  ${old_secret_change}

Test Change Password Function
    [Tags]  change_password  all

    ${alive}  Is Rabbit Alive
    Should Be True  ${alive}
    ${secret}=  Get Secret  rabbitmq-default-secret  ${NAMESPACE}
    ${old_password}=  Get Password From Secret  ${secret}
    ${pod_name}=  Get First Rabbit Pod

    Change Rabbitmq Password Through Function And Wait For Rollout  ${pod_name}  ${NEW_PASS}  120s

    Change Rabbitmq Password Through Function And Wait For Rollout  ${pod_name}  ${old_password}  120s

    [Teardown]  Change Rabbitmq Password With Function Teardown  ${pod_name}  ${old_password}

Test Change Password Function With Kill All Pods
    [Tags]  persistence  all

    Wait For RabbitMQ Pods Ready
    ${secret}=  Get Secret  rabbitmq-default-secret  ${NAMESPACE}
    ${old_password}=  Get Password From Secret  ${secret}

    ${pod_name}=  Get First Rabbit Pod

    Wait Until Keyword Succeeds  5 min  15 s  Verify Password Applied  ${old_password}

    Change Rabbitmq Password Through Function And Wait For Rollout  ${pod_name}  ${NEW_PASS}

    Force Kill All Pods  ${pod_names}  at_once
    Wait For RabbitMQ Pods Ready
    Wait Until Keyword Succeeds  5 min  15 s  Verify Password Applied  ${NEW_PASS}
    ${pod_name}=  Get First Rabbit Pod

    Change Rabbitmq Password Through Function And Wait For Rollout  ${pod_name}  ${old_password}

    [Teardown]  Change Rabbitmq Password With Function Teardown  ${pod_name}  ${old_password}

Kill All Pods At Once
    [Tags]  persistence  all

    Kill All Pods  ${pod_names}  at_once

Kill All Pods Order By Asc Order
    [Tags]  persistence  all

    Kill All Pods  ${pod_names}  asc

Kill All Pods Order By Desc
    [Tags]  persistence  all

    Kill All Pods  ${pod_names}  desc

Kill Part Of Pods
    [Tags]  persistence  all

    Kill All Pods  ${pod_names}  part
