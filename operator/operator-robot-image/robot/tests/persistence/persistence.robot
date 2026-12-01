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

Password In Secret Equals
    [Arguments]  ${password}
    ${secret}=  Get Secret  rabbitmq-default-secret  ${NAMESPACE}
    ${current_password}=  Get Password From Secret  ${secret}
    Should Be Equal As Strings  ${current_password}  ${password}

Verify Password On All Nodes
    [Arguments]  ${password}
    Get All Rabbit Pods
    Should Not Be Empty  ${pod_names}  no RabbitMQ pods to check the password on
    ${secret}=  Get Secret  rabbitmq-default-secret  ${NAMESPACE}
    ${username}=  Get User From Secret  ${secret}
    FOR  ${pod}  IN  @{pod_names}
        ${result}  ${error}=  Execute Command In Pod  ${pod}  ${NAMESPACE}
        ...  curl -s -o /dev/null -w '%{http_code}' -u '${username}:${password}' http://127.0.0.1:15672/api/overview
        Should Contain  ${result}  200
        ...  node ${pod} does not accept the password: result=${result} error=${error}
    END

Verify Password Applied
    [Arguments]  ${password}
    Password In Secret Equals  ${password}
    Verify Password On All Nodes  ${password}

Verify RabbitMQ Accepts Password
    [Arguments]  ${password}
    Verify Password On All Nodes  ${password}

Wait Until Cluster Is Ready
    ${replicas}=  Get Rabbitmq Replicas
    Wait Until Keyword Succeeds  20 min  20 s  Check Cluster  ${replicas}

Reapply Rabbitmq Password In Pod
    [Arguments]  ${password}
    ${pod_name}=  Get First Rabbit Pod
    Change Rabbitmq Password With Function  ${pod_name}  ${password}

Password Accepted On All Nodes Or Reapplied
    [Arguments]  ${password}
    ${ok}=  Run Keyword And Return Status
    ...  Wait Until Keyword Succeeds  5 min  30 s  Verify Password On All Nodes  ${password}
    IF  not ${ok}
        Reapply Rabbitmq Password In Pod  ${password}
        Wait Until Keyword Succeeds  5 min  30 s  Verify Password On All Nodes  ${password}
    END

Wait Until Operator Applies Credentials
    [Arguments]  ${password}  ${check_secret}=${TRUE}  ${timeout}=35 min  ${require_rollout}=${TRUE}
    Reset Credentials Rollout Watch
    ${rollout_finished}=  Run Keyword And Return Status
    ...  Wait Until Keyword Succeeds  ${timeout}  15 s  Credentials Rollout Finished
    IF  not ${rollout_finished} and ${require_rollout}
        Fail  the operator did not report the credentials rollout as finished
    ELSE IF  not ${rollout_finished}
        Log  the operator did not report the credentials rollout as finished, verifying the password directly  WARN
    END
    IF  ${check_secret}
        Wait Until Keyword Succeeds  10 min  15 s  Password In Secret Equals  ${password}
    END
    Wait For RabbitMQ Pods Ready  20 min
    Password Accepted On All Nodes Or Reapplied  ${password}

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
    [Arguments]  ${pod_name}  ${password}  ${timeout}=35 min
    Change Rabbitmq Password With Function  ${pod_name}  ${password}
    Wait Until Operator Applies Credentials  ${password}  timeout=${timeout}  require_rollout=${FALSE}

Change Rabbitmq Password With Operator Teardown
    [Arguments]  ${pod_name}  ${old_password}  ${secret_change}

    Run Keyword If  '${pod_name}' != '${EMPTY}' and '${old_password}' != '${EMPTY}'
    ...  Run Keyword And Ignore Error  Change Rabbitmq Password With Function  ${pod_name}  ${old_password}
    Run Keyword If  '${secret_change}' != '${EMPTY}'
    ...  Run Keyword And Ignore Error  Set Secret Change Field  ${secret_change}

Ensure Original Password
    [Arguments]  ${pod_name}  ${password}
    ${secret}=  Get Secret  rabbitmq-default-secret  ${NAMESPACE}
    ${current_password}=  Get Password From Secret  ${secret}
    IF  '${current_password}' != '${password}'
        Wait Until Keyword Succeeds  15 min  30 s  Change Rabbitmq Password With Function  ${pod_name}  ${password}
        Wait Until Operator Applies Credentials  ${password}  timeout=15 min  require_rollout=${FALSE}
    ELSE
        Password Accepted On All Nodes Or Reapplied  ${password}
    END

Change Rabbitmq Password With Function Teardown
    [Arguments]  ${pod_name}  ${old_password}
    Run Keyword If Test Failed
    ...  Run Keyword And Ignore Error  Ensure Original Password  ${pod_name}  ${old_password}
    Run Keyword If Test Passed  Ensure Original Password  ${pod_name}  ${old_password}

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

    Change Rabbitmq Password Through Function And Wait For Rollout  ${pod_name}  ${NEW_PASS}

    Change Rabbitmq Password Through Function And Wait For Rollout  ${pod_name}  ${old_password}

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
